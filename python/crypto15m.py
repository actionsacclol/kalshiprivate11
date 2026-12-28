from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Optional

import httpx

import cf_ws
import kalshi_api
import kalshi_auth
import kalshi_index
import kalshi_ws
import indicators
import latency
import outside_data
import price_tape
import spot_ws

logger = logging.getLogger(__name__)


SERIES: list[dict[str, str]] = [
    {"asset": "BTC",  "series": "KXBTC15M",  "cg": "bitcoin"},
    {"asset": "ETH",  "series": "KXETH15M",  "cg": "ethereum"},
    {"asset": "SOL",  "series": "KXSOL15M",  "cg": "solana"},
    {"asset": "XRP",  "series": "KXXRP15M",  "cg": "ripple"},
    {"asset": "DOGE", "series": "KXDOGE15M", "cg": "dogecoin"},
    {"asset": "HYPE", "series": "KXHYPE15M", "cg": "hyperliquid"},
    {"asset": "BNB",  "series": "KXBNB15M",  "cg": "binancecoin"},
]

ALL_ASSETS = [s["asset"] for s in SERIES]


def asset_enabled(cfg: dict, asset: str) -> bool:
    """True if the executor may open NEW positions on `asset`. None/missing
    `crypto15m_assets` = all enabled; a list restricts to those symbols (an
    empty list disables every asset). Monitoring/snapshots are unaffected —
    this only gates entries."""
    raw = (cfg or {}).get("crypto15m_assets")
    if isinstance(raw, list):
        return asset.upper() in {str(a).upper() for a in raw}
    return True  # None / unset → all enabled

_DEFAULTS: dict[str, float] = {
    "time_delay_min": 8.0,
    "entry_threshold": 0.95,
    "exit_threshold": 0.40,
    "entry_max": 0.98,
    "min_delta_pct": 0.0,
    "entry_diff": 0.02,
}

_COINBASE_URL = "https://api.coinbase.com/v2/prices/{sym}-USD/spot"
_COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
_SPOT_CACHE_TTL = 10.0
_QUARTER_SEC = 15 * 60

_spot_client: Optional[httpx.AsyncClient] = None

_spot_cache: dict = {"at": 0.0, "spots": {}, "source": "none"}
# asset -> where the price fetch_spots last handed out for it came from:
# 'kalshi-cf' (the index itself), 'coinbase-ws', or the polled source's name.
# One label for all seven coins could not say that BTC was the real index and
# BNB a polled price ten seconds old.
_last_sources: dict[str, str] = {}

_window_open: dict[tuple[str, int], float] = {}


def _get_spot_client() -> httpx.AsyncClient:
    global _spot_client
    if _spot_client is None or _spot_client.is_closed:
        # Counted, so the Privacy panel shows real numbers for the price
        # feeds rather than a blank. These run every few seconds while the 15m
        # engine is on, and used to report no measurement at all.
        _spot_client = httpx.AsyncClient(
            timeout=8.0,
            headers={"Accept": "application/json", "User-Agent": "KryptTrader/1.0"},
            event_hooks=kalshi_api.counting_hooks(),
        )
    return _spot_client


async def close_clients() -> None:
    global _spot_client
    if _spot_client and not _spot_client.is_closed:
        try:
            await _spot_client.aclose()
        except Exception:
            pass
    _spot_client = None


def _const(cfg: dict, key: str) -> float:
    try:
        return float(cfg.get(f"crypto15m_{key}", _DEFAULTS[key]))
    except (TypeError, ValueError):
        return _DEFAULTS[key]


def _to_float(v) -> float:
    if v is None:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _price_dollars(m: dict, key: str) -> float:
    d = m.get(f"{key}_dollars")
    if d is not None:
        return _to_float(d)
    return _to_float(m.get(key)) / 100.0


def _mid_up(yes_bid: float, yes_ask: float, last_price: float) -> float:
    """Up/yes probability (0..1) from quotes. Average ONLY when both sides are
    present — a one-sided book must use the single quote, never (bid+0)/2, which
    halves the probability and trips spurious stop-loss sells / wrong-side rule
    entries. Falls back to last_price when the book is empty."""
    if yes_bid and yes_ask:
        up = (yes_bid + yes_ask) / 2
    elif yes_bid:
        up = yes_bid
    elif yes_ask:
        up = yes_ask
    else:
        up = last_price
    return max(0.0, min(1.0, up))


def _parse_close_epoch(close_time: str) -> Optional[float]:
    if not close_time:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            ct = datetime.strptime(close_time, fmt)
            if ct.tzinfo is None:
                ct = ct.replace(tzinfo=timezone.utc)
            return ct.timestamp()
        except ValueError:
            continue
    return None


async def _spots_coinbase(client: httpx.AsyncClient) -> dict[str, float]:
    async def one(s: dict) -> tuple[str, Optional[float]]:
        try:
            r = await client.get(_COINBASE_URL.format(sym=s["asset"]))
            r.raise_for_status()
            amt = ((r.json() or {}).get("data") or {}).get("amount")
            return s["asset"], (float(amt) if amt is not None else None)
        except Exception:
            return s["asset"], None

    results = await asyncio.gather(*[one(s) for s in SERIES])
    return {a: px for a, px in results if px is not None}


async def _spots_coingecko(client: httpx.AsyncClient) -> dict[str, float]:
    ids = ",".join(s["cg"] for s in SERIES)
    resp = await client.get(_COINGECKO_URL, params={"ids": ids, "vs_currencies": "usd"})
    resp.raise_for_status()
    data = resp.json()
    out: dict[str, float] = {}
    for s in SERIES:
        px = (data.get(s["cg"]) or {}).get("usd")
        if px is not None:
            out[s["asset"]] = float(px)
    return out


# CryptoCompare used to be first here. It now answers every keyless call with
# 401 "API key required" (checked 2026-12-25), so each 10 s refresh made one
# outside request that could only fail before Coinbase was asked. The app has
# no key of its own and asks the user for none: removed.
# What Coinbase gives here is its LAST TRADE (the same number as the `price`
# of its exchange ticker when compared), with no time on it: for a coin that
# trades rarely there (BNB) it can be a minute old and off the current bid and
# ask. spot_ws can tell and drops such a price; this read cannot.
_SPOT_SOURCES = [
    ("coinbase", _spots_coinbase),
    ("coingecko", _spots_coingecko),
]


async def fetch_spots() -> tuple[dict[str, float], str]:
    # Spot priority chain, best-first overlay:
    #   1. cf_ws  — Kalshi's own CF Benchmarks value feed: the EXACT index the
    #      markets settle on, pushed ~1/sec over the authed socket.
    #   2. spot_ws — Coinbase (a BRTI constituent) as the keyless proxy.
    #   3. REST chain (Coinbase → CoinGecko) for whatever the sockets don't
    #      cover and whenever they're down.
    # Strict accelerator: never worse than pure REST.
    cf = cf_ws.fresh_spots()
    cb = spot_ws.fresh_spots()

    loop = asyncio.get_event_loop()
    now = loop.time()
    if _spot_cache["spots"] and (now - _spot_cache["at"]) < _SPOT_CACHE_TTL:
        base, source = dict(_spot_cache["spots"]), _spot_cache["source"]
    else:
        base, source = {}, "unavailable"
        client = _get_spot_client()
        for name, fn in _SPOT_SOURCES:
            try:
                spots = await fn(client)
            except Exception as e:
                logger.debug(f"crypto15m spot source {name} failed: {e}")
                continue
            if spots:
                _spot_cache.update(at=now, spots=dict(spots), source=name)
                base, source = dict(spots), name
                break
        if not base and _spot_cache["spots"]:
            base, source = dict(_spot_cache["spots"]), f"{_spot_cache['source']} (stale)"

    merged = {**base, **cb, **cf}
    _last_sources.clear()
    _last_sources.update({a: ("kalshi-cf" if a in cf else "coinbase-ws" if a in cb else source)
                          for a in merged})
    if not merged:
        return base, source
    parts = []
    if cf:
        parts.append("kalshi-cf")
    if cb and (set(cb) - set(cf)):
        parts.append("coinbase-ws")
    if set(merged) - set(cf) - set(cb):
        parts.append(source)
    return merged, "+".join(parts) if parts else source


# ───────── underlying technical indicators (detection-only) ───────────
#
# MACD/RSI on the underlying's 1-minute closes, surfaced as OPTIONAL rule
# fields + logged by the recorder so backtest.py can measure whether they add
# edge before they ever gate a trade. Candles come from Hyperliquid's public
# `candleSnapshot` (keyless, US-reachable, and it lists every asset we track
# incl. HYPE/BNB). One POST per asset, cached ~60s (candles are 1-minute, so
# polling faster only spends rate limit). Fully degradable: any failure leaves
# the indicator fields None, like a missing market.
# These are PERPETUAL-futures candles. Downloaded history works the same
# fields out from Coinbase SPOT candles, and the two differ for the thinner
# coins: market_history.indicator_source_caveat has the numbers. One source
# for both is the fix; until then each side says which it uses.
_HYPERLIQUID_URL = "https://api.hyperliquid.xyz/info"
# Minutes of 1-min history to pull — enough warm-up for a stable MACD signal
# line (slow 26 + signal 9 = 35) with comfortable headroom.
_INDICATOR_LOOKBACK_MIN = 90
_INDICATOR_CACHE_TTL = 60.0
# asset -> {"at": loop_time, "data": {macdHist, macdCross, rsi, ...}}
_indicator_cache: dict[str, dict] = {}


async def _fetch_closes(
    asset: str, client: httpx.AsyncClient, lookback_min: int
) -> tuple[list[float], list[float]]:
    """The last `lookback_min` one-minute (closes, volumes) for `asset` from
    Hyperliquid, oldest→newest and index-aligned. Volume powers the true VWAP
    field; a candle missing either is skipped so the two lists stay aligned.
    Empty lists on any error (caller degrades to None fields)."""
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    body = {
        "type": "candleSnapshot",
        "req": {
            "coin": asset,
            "interval": "1m",
            "startTime": now_ms - int(lookback_min) * 60_000,
            "endTime": now_ms,
        },
    }
    resp = await client.post(_HYPERLIQUID_URL, json=body)
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        raise RuntimeError("unexpected candleSnapshot shape")
    closes: list[float] = []
    volumes: list[float] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        c = r.get("c")
        if not c:
            continue
        try:
            closes.append(float(c))
        except (TypeError, ValueError):
            continue
        try:
            volumes.append(float(r.get("v")) if r.get("v") is not None else 0.0)
        except (TypeError, ValueError):
            volumes.append(0.0)
    return closes, volumes


async def asset_indicators(asset: str) -> dict:
    """MACD/RSI bundle for one asset's underlying, cached ~60s and shared by
    the monitor poll, executor tick and recorder. All-None on any failure or
    until there's enough candle history."""
    loop = asyncio.get_event_loop()
    now = loop.time()
    cached = _indicator_cache.get(asset)
    if cached and (now - cached["at"]) < cached.get("ttl", _INDICATOR_CACHE_TTL):
        return cached["data"]
    try:
        closes, volumes = await _fetch_closes(asset, _get_spot_client(), _INDICATOR_LOOKBACK_MIN)
        data = indicators.compute(closes, volumes)
        _indicator_cache[asset] = {"at": now, "data": data, "ttl": _INDICATOR_CACHE_TTL}
        return data
    except Exception as e:
        logger.debug(f"crypto15m indicators {asset} failed: {e}")
        # Don't blank MACD/RSI rule fields for a full 60s on a transient fetch
        # failure — keep the last good bundle (if any) and retry sooner.
        data = cached["data"] if cached else indicators.compute([])
        _indicator_cache[asset] = {"at": now, "data": data, "ttl": 10.0}
        return data


def _blank_asset(entry: dict, spot: Optional[float], error: Optional[str] = None) -> dict:
    return {
        "asset": entry["asset"], "series": entry["series"],
        "spotUsd": spot, "open15mUsd": None, "deltaUsd": None, "deltaPct": None,
        "hasMarket": False, "ticker": None, "closeTime": None, "minsLeft": None,
        "upProb": None, "downProb": None, "favorite": None,
        "favoritePrice": None, "entryCost": None, "yesBid": None, "yesAsk": None,
        "inWindow": False, "signal": False, "openMarketCount": 0, "error": error,
        # timing + cross-asset correlation (filled in by snapshot()); exposed as
        # optional rule-builder fields, never forced gates.
        "hourUtc": None, "weekdayUtc": None, "peersAgree": None, "marketBias": None,
        # Up + Down ≠ $1 arbitrage (market-neutral edge), detection-only.
        "upAsk": None, "downAsk": None, "arbEdgeCents": None, "arbSignal": None,
        # underlying technical indicators (detection-only, optional rule fields).
        "macd": None, "macdSignal": None, "macdHist": None,
        "macdCross": None, "rsi": None,
        # spot-vs-strike settlement model (detection-only rule fields).
        "strikeUsd": None, "strikeSource": None, "deltaSignedPct": None, "sigma1m": None,
        "modelProb": None, "edgeNetCents": None,
        # Where THIS coin's spotUsd came from (see _last_sources; '+index' when
        # it was moved onto Kalshi's index by the measured gap), and Kalshi's
        # own public series of the number these markets settle on
        # (kalshi_index): its newest 60-second average and how old that is,
        # and how far the coin price source stood from it, in basis points.
        "spotSource": None, "indexAvg60Usd": None, "indexAgeSec": None, "spotVsIndexBp": None,
        # where yesBid/yesAsk came from ('feed' | 'book' | 'list', see
        # _asset_snapshot), when (engine ms), and the contracts at each.
        "quoteSource": None, "quoteMs": None, "yesBidSize": None, "yesAskSize": None,
        # prints of the final-minute settlement average already observed via
        # the Coinbase WS sampler (0 outside the final minute / feed cold).
        "settlePrints": 0,
        # The coin's own futures market: funding, premium, open interest
        # (outside_data, filled in by snapshot()).
        **outside_data.BLANK,
    }


def hours_ok(cfg: dict, hour: Optional[int] = None) -> bool:
    # Explicit per-hour allowlist wins over the start/end window when present
    # (None = use the window; a list = trade ONLY those UTC hours, empty = never).
    hrs = (cfg or {}).get("crypto15m_hours")
    if isinstance(hrs, list):
        if hour is None:
            hour = datetime.now(timezone.utc).hour
        return int(hour) in {int(h) for h in hrs}
    try:
        start = int(cfg.get("crypto15m_hours_start_utc", 0) or 0)
        end = int(cfg.get("crypto15m_hours_end_utc", 24) or 24)
    except (TypeError, ValueError):
        return True
    start, end = start % 24, (end % 24 if end != 24 else 24)
    if start == end or (start == 0 and end == 24):
        return True
    if hour is None:
        hour = datetime.now(timezone.utc).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _market_strike(m: dict) -> Optional[float]:
    """The market's strike / reference price — the level the underlying must be
    above at close for YES/up to win. The self-tracked `open15m` (first cached
    spot seen after the boundary) drifts from Kalshi's actual strike, and is
    plain WRONG after a mid-window restart; the market object carries the real
    number, so prefer it always."""
    for k in ("floor_strike", "floor_strike_dollars", "cap_strike",
              "strike", "strike_dollars"):
        v = m.get(k)
        if v in (None, ""):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            return f
    return None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def model_up_prob(
    spot: Optional[float], strike: Optional[float],
    sigma_1m: Optional[float], mins_left: Optional[float],
) -> Optional[float]:
    """Terminal-spot model P(up): probability the spot ends above the strike at
    close, treating the remaining move as N(0, (σ√t·spot)²) with σ the realized
    1-minute return vol. Kept as the simple fallback — settlement_up_prob is
    the production model (Kalshi settles on a 60s AVERAGE, not the endpoint)."""
    if spot is None or strike is None or sigma_1m is None or mins_left is None:
        return None
    if spot <= 0 or strike <= 0 or sigma_1m <= 0:
        return None
    t = max(0.05, float(mins_left))  # floor: at 3s left a 0-σ window divides by 0
    sd_abs = sigma_1m * math.sqrt(t) * spot
    if sd_abs <= 0:
        return None
    return max(0.0, min(1.0, _norm_cdf((spot - strike) / sd_abs)))


# Kalshi settlement = the average of ~one print per second over the final
# minute (CF Benchmarks Real-Time Index). 60 prints, fixed.
_SETTLE_PRINTS = 60
# Variance of the mean of a 60-print random walk, in "equivalent minutes" of
# terminal diffusion: Σ_{i,j≤n} min(i,j) = n(n+1)(2n+1)/6 seconds² → for n=60,
# (60·61·121/6)/60²/60 ≈ 0.342 min. The averaging makes settlement ~3× less
# variable than the final-minute endpoint — a terminal model systematically
# UNDERprices deep favorites near the close.
_SETTLE_AVG_EQUIV_MIN = (60 * 61 * 121 / 6) / (60.0 ** 2) / 60.0


def settlement_up_prob(
    spot: Optional[float], strike: Optional[float],
    sigma_1m: Optional[float], mins_left: Optional[float],
    *, partial_sum: float = 0.0, partial_count: int = 0, basis_sd: float = 0.0,
) -> Optional[float]:
    """P(up) under Kalshi's REAL settlement rule: the mean of ~60 one-second
    index prints over the final minute, not the terminal spot.

    Outside the final minute: diffusion to the window start plus the fixed
    variance of the 60-print average (≈0.342 min equivalent — continuous with
    the in-window branch at exactly 1 minute left).

    Inside the final minute the settlement value is being REALIZED print by
    print: `partial_sum/partial_count` are the prints already observed (from
    spot_ws.window_partial); only the future prints are uncertain, so with 30
    of 60 in, half the settlement is already locked. Elapsed-but-unobserved
    prints (feed started late) are approximated at the current spot — a small
    bias toward spot, zero variance, strictly better than ignoring them.

    `basis_sd`: how far `spot` may stand from the index the market settles on,
    as a fraction of the price (kalshi_index.basis_sd_bp / 1e4; 0 when spot IS
    the index, or nothing was measured). It only ever moves the answer toward
    0.5. Without it Coinbase's price 0.7 bp over a strike, 11 s from the
    close, read "100% Up" on a market that settled Down."""
    if spot is None or strike is None or sigma_1m is None or mins_left is None:
        return None
    basis_var = (max(0.0, float(basis_sd or 0.0)) * spot) ** 2
    if spot <= 0 or strike <= 0 or sigma_1m <= 0:
        return None

    if mins_left > 1.0:
        t_eff = (float(mins_left) - 1.0) + _SETTLE_AVG_EQUIV_MIN
        sd = math.sqrt((sigma_1m * math.sqrt(t_eff) * spot) ** 2 + basis_var)
        if sd <= 0:
            return None
        return max(0.0, min(1.0, _norm_cdf((spot - strike) / sd)))

    n_future = max(1, int(round(max(0.0, float(mins_left)) * 60.0)))
    n_future = min(n_future, _SETTLE_PRINTS)
    elapsed = _SETTLE_PRINTS - n_future
    k = max(0, min(int(partial_count or 0), elapsed))
    s = float(partial_sum or 0.0) if k > 0 else 0.0
    if k > 0 and partial_count and k < int(partial_count):
        # Clock skew put more observed prints than elapsed seconds — scale the
        # sum down to the k we can attribute.
        s = s * (k / float(partial_count))
    missing = elapsed - k
    mean = (s + (missing + n_future) * spot) / float(_SETTLE_PRINTS)
    sigma_1s = sigma_1m / math.sqrt(60.0)
    var = (
        (spot * sigma_1s) ** 2
        * (n_future * (n_future + 1) * (2 * n_future + 1) / 6.0)
        / float(_SETTLE_PRINTS ** 2)
    )
    var += basis_var
    if var <= 0:
        return None
    return max(0.0, min(1.0, _norm_cdf((mean - strike) / math.sqrt(var))))


def _fee_cents(price_cents: float, contracts: int = 1) -> float:
    """Kalshi taker fee in cents/contract, CEIL-aware: Kalshi rounds the
    per-order fee UP to the next cent, so a 1-lot at 97c pays 1.0c — not the
    0.20c the continuous 7·p·(1−p) curve claims. The continuous model
    overstated net edge by up to ~0.8c exactly at the deep-favorite prices
    the sniper buys. Defaults to the 1-lot (worst, most conservative) fee;
    per-contract fee only falls as size grows."""
    import backtest as _bt
    p = max(1.0, min(99.0, price_cents)) / 100.0
    # tick: whole cents, spelled out because the backtest's default is finer and
    # this number gates live entries.
    return _bt.kalshi_fee_per_contract(
        p, contracts=max(1, int(contracts)), tick=0.01) * 100.0


def model_edge_net_cents(
    up_prob: Optional[float], yes_ask: Optional[float], no_ask: Optional[float],
) -> Optional[float]:
    """Best fee-adjusted cents of edge the settlement model sees on EITHER
    side: buy-up edge = P(up)·100 − upAsk − fee, buy-down mirrored. Positive =
    the model thinks a side is underpriced net of the taker fee; the sign of
    which side is implied by upProb vs the asks. None when the model or both
    asks are unavailable."""
    if up_prob is None:
        return None
    edges = []
    if yes_ask and 0 < yes_ask < 1:
        ask_c = yes_ask * 100.0
        edges.append(up_prob * 100.0 - ask_c - _fee_cents(ask_c))
    if no_ask and 0 < no_ask < 1:
        ask_c = no_ask * 100.0
        edges.append((1.0 - up_prob) * 100.0 - ask_c - _fee_cents(ask_c))
    if not edges:
        return None
    return round(max(edges), 2)


def _track_window_open(asset: str, window_start: int, spot: Optional[float],
                       spot_by: float = 1.0) -> Optional[float]:
    """The first price seen in this window, on the level `spot` is on now.
    Kept as the source's own price: `spot_by` (kalshi_index.shift) changes
    inside a window, and the first price kept under one factor beside a spot
    under another read as a move of the coin that never happened."""
    if spot is None:
        return None
    key = (asset, window_start)
    if key not in _window_open:
        _window_open[key] = spot * spot_by
        if len(_window_open) > 200:
            for old in sorted(_window_open, key=lambda k: k[1])[:50]:
                _window_open.pop(old, None)
    return _window_open[key] / spot_by


async def _asset_snapshot(entry: dict, spot: Optional[float], cfg: dict, now_epoch: float,
                          read_top=None, spot_by: float = 1.0) -> dict:
    """`read_top`: how to read a market's current top of book
    (kalshi_api.fetch_top_of_book; snapshot() passes it). Without one there is
    no current price to be had from REST: see `source` below.
    `spot_by`: what `spot` was divided by to put it on Kalshi's index
    (kalshi_index.shift; 1.0 = it is the source's own price). The feed's
    final-minute samples are moved by the same factor."""
    asset, series = entry["asset"], entry["series"]
    try:
        markets, _ = await kalshi_api.fetch_markets(
            status="open", series_ticker=series, limit=200,
        )
    except Exception as e:
        return _blank_asset(entry, spot, f"market fetch failed: {e}")

    candidates: list[tuple[float, dict]] = []
    for m in markets:
        ce = _parse_close_epoch(m.get("close_time", ""))
        if ce is None or ce <= now_epoch:
            continue
        candidates.append((ce, m))

    out = _blank_asset(entry, spot)
    out["openMarketCount"] = len(candidates)
    if not candidates:
        return out

    candidates.sort(key=lambda x: x[0])
    close_epoch, m = candidates[0]
    ticker = m.get("ticker") or ""
    if ticker and m.get("event_ticker"):
        _know_event(ticker, str(m["event_ticker"]))

    # Where the price comes from. Kalshi's market list is cached and was about
    # 25 s behind the market when measured (2026-12-24: list 44/45c, order book
    # and trades 33/34c), so it only FINDS the market and its strike:
    #   feed  the websocket ticker, if it spoke in the last 10 s (Live only);
    #   book  the top of the order book read right now: Paper always, Live
    #         when the ticker is quiet or the socket is down;
    #   list  Live only, when the book could not be read either. It is shown,
    #         but nothing new is bought on it (crypto15m_trader.on_list_price:
    #         Live went on buying on it) and it is never recorded as a current
    #         price (price_tape.on_snapshot, crypto15m_record).
    # Recording the list price under a fresh stamp next to a live coin price
    # gave backtests 4 to 11c per contract that the market never offered.
    # On Kalshi's complementary book the NO ask is exactly 100c − yes_bid, so
    # one top of book covers both sides.
    source, quote_ms, bid_size, ask_size = "list", None, None, None
    wsq = kalshi_ws.ticker_quote(ticker)
    if wsq:
        ts_ms = float(wsq.get("ts_ms") or 0)
        if ts_ms > 0 and (now_epoch * 1000.0 - ts_ms) <= 10_000.0:
            yb, ya = wsq.get("yes_bid_cents"), wsq.get("yes_ask_cents")
            lp = wsq.get("last_cents")
            # Both sides or neither: with the bid alone, the list's ask (about
            # 25 s old) stayed in under the name "feed". The order book below
            # says what the ask is, or that there is none.
            if yb is not None and ya is not None:
                m = dict(m)
                m["yes_bid_dollars"] = yb / 100.0
                m["no_ask_dollars"] = (100 - yb) / 100.0
                m["yes_ask_dollars"] = ya / 100.0
                if lp is not None:
                    m["last_price_dollars"] = lp / 100.0
                source, quote_ms = "feed", int(ts_ms)
                bid_size, ask_size = _feed_sizes(ticker, yb, ya)
    if source == "list":
        try:
            top = await read_top(ticker) if (read_top is not None and ticker) else None
        except Exception as e:     # an unread book must not cost Live the coin
            logger.debug(f"crypto15m top of book {ticker} failed: {e}")
            top = None
        if top is not None:
            yb, ya = top["yes_bid_cents"], top["yes_ask_cents"]
            m = dict(m)
            # Written the way Kalshi's own list writes a side nobody quotes
            # (bid 0, ask 1.00), so every rule below reads it as it always has.
            m["yes_bid_dollars"] = (yb or 0) / 100.0
            m["yes_ask_dollars"] = (100 if ya is None else ya) / 100.0
            m["no_ask_dollars"] = (100 - (yb or 0)) / 100.0
            source, quote_ms = "book", top["read_ms"]
            bid_size, ask_size = top["yes_bid_size"], top["yes_ask_size"]
            _keep_book_read(ticker, top)
        elif kalshi_auth.is_paper():
            # Paper has no feed to fall back on, and the list price is not a
            # price to trade, fill or record on: this pass the coin has none.
            _know_window(ticker, asset, close_epoch)
            out["error"] = "No current price from Kalshi right now."
            return out

    window_start = int(close_epoch - _QUARTER_SEC)
    open15m = _track_window_open(asset, window_start, spot, spot_by)
    # Reference level: Kalshi's actual strike when the market carries it (it
    # does for the up/down series); the self-tracked window-open spot is only
    # the fallback — it can be a pre-window price up to ~14s stale and is wrong
    # for any window observed first mid-way (e.g. right after an app start).
    strike = _market_strike(m)
    ref = strike if strike is not None else open15m
    delta_signed = ((spot - ref) / ref) if (ref and spot is not None) else None
    delta = abs(spot - ref) if (ref is not None and spot is not None) else None
    delta_pct = abs(delta_signed) if delta_signed is not None else None

    yes_bid = _price_dollars(m, "yes_bid")
    yes_ask = _price_dollars(m, "yes_ask")
    # An ask of 1.00 is Kalshi's "nobody offers", on its lists, its order book
    # reads and its live ticker alike (1,069 ticker messages over one close,
    # 2026-12-25: 342 with no ask, every one "1.0000" with size "0.00", and the
    # order book agreed each time; no bid was "0.0000"). It is not a price, so
    # it is not averaged in: a 60c bid with no ask showed as 80% and counted
    # as a two-sided book. `yesAsk` itself stays 1.0, which says "nobody".
    real_ask = yes_ask if 0.0 < yes_ask < 1.0 else 0.0
    up = _mid_up(yes_bid, real_ask, _price_dollars(m, "last_price"))
    down = 1.0 - up
    favorite = "up" if up >= down else "down"
    fav_price = up if favorite == "up" else down

    no_ask = _price_dollars(m, "no_ask")
    entry_cost = yes_ask if favorite == "up" else (no_ask if no_ask else 1.0 - yes_bid)
    entry_cost = max(0.0, min(1.0, entry_cost))

    mins_left = (close_epoch - now_epoch) / 60.0
    hour_utc = datetime.fromtimestamp(now_epoch, timezone.utc).hour
    weekday_utc = datetime.fromtimestamp(now_epoch, timezone.utc).weekday()
    # HARD floor on new entries: Kalshi's final 60s IS the settlement sampling
    # window (the 60-print average is being computed), and binary gamma is at
    # its maximum — a favorite bought at 89c with 37s left can settle at 0
    # (real trade #250: −$7.12, the session's biggest loss). No signal fires
    # inside the final minute regardless of the entry-window setting.
    in_window = 1.0 <= mins_left <= _const(cfg, "time_delay_min")
    # Strict threshold (default ON): entry_threshold is a HARD floor on the
    # price actually paid (the executable ask of the favorite side), not just
    # the mid-derived probability. On thin/one-sided books the mid can call an
    # 85c favorite while the real ask is way below (e.g. a 71c NO) — the
    # favorite isn't actually that strong, so no signal. Also requires a
    # two-sided book: a mid built from one quote or last_price is exactly the
    # degenerate snapshot that produces those phantom favorites.
    strict = bool(cfg.get("crypto15m_strict_threshold", True))
    two_sided = bool(yes_bid and real_ask)
    # min_delta_pct is direction-AWARE when the signed move is known: the
    # underlying must have moved toward the favorite by ≥ the gate, not merely
    # moved (an adverse move used to satisfy the old abs() check — buying the
    # favorite precisely as the spot ran against it).
    min_dp = _const(cfg, "min_delta_pct")
    if delta_signed is None or min_dp <= 0:
        delta_ok = True
    elif favorite == "up":
        delta_ok = delta_signed >= min_dp
    else:
        delta_ok = delta_signed <= -min_dp
    signal = (
        in_window
        and hours_ok(cfg)
        and fav_price >= _const(cfg, "entry_threshold")
        and entry_cost <= _const(cfg, "entry_max")
        and delta_ok
        and (not strict or (two_sided and entry_cost >= _const(cfg, "entry_threshold")))
    )

    out.update({
        "open15mUsd": open15m, "deltaUsd": delta, "deltaPct": delta_pct,
        # 'open' = Kalshi has not published this market's strike yet (the first
        # seconds: at most 18 s when measured, see market_history._STRIKE_AFTER_MIN)
        # and strikeUsd is only our own first spot price.
        "strikeUsd": ref,
        "strikeSource": None if ref is None else ("kalshi" if strike is not None else "open"),
        "deltaSignedPct": (
            round(delta_signed, 6) if delta_signed is not None else None
        ),
        "hasMarket": True, "ticker": m.get("ticker"),
        "closeTime": m.get("close_time"), "minsLeft": round(mins_left, 2),
        "upProb": round(up, 4), "downProb": round(down, 4),
        "favorite": favorite, "favoritePrice": round(fav_price, 4),
        "entryCost": round(entry_cost, 4),
        "yesBid": round(yes_bid, 4) if yes_bid else None,
        "yesAsk": round(yes_ask, 4) if yes_ask else None,
        "inWindow": in_window, "signal": signal, "hourUtc": hour_utc, "weekdayUtc": weekday_utc,
        "quoteSource": source, "quoteMs": quote_ms,
        "yesBidSize": bid_size, "yesAskSize": ask_size,
    })

    # Both sides' asks are always exposed — the pairs engine and rule builder
    # need them regardless of the arb detector toggle.
    out["upAsk"] = round(yes_ask, 4) if yes_ask else None
    out["downAsk"] = round(no_ask, 4) if no_ask else None

    # Up + Down ≠ $1 arbitrage detection (market-neutral edge). Detection only.
    # On Kalshi a single binary market carries both sides, so if yes_ask + no_ask
    # sums below $1 you could buy both for a locked profit — computed for free
    # from the quotes we already have (no extra API call).
    if cfg.get("crypto15m_arb_detect", True) and yes_ask and no_ask:
        thresh = float(cfg.get("crypto15m_arb_min_edge_cents", 1.0) or 0.0)
        up_ask_c = round(yes_ask * 100.0, 1)
        dn_ask_c = round(no_ask * 100.0, 1)
        edge_c = round(100.0 - (up_ask_c + dn_ask_c), 1)
        out["arbEdgeCents"] = edge_c
        out["arbSignal"] = edge_c >= thresh

    # Underlying MACD/RSI (record → rule field; does NOT drive entries unless a
    # user composes a rule on macdHist/macdCross/rsi). Cached ~60s per asset.
    # Hard-cap the (non-critical) fetch so a slow Hyperliquid call can't blow the
    # whole asset-snapshot budget; degrades to all-None and retries next pass.
    if cfg.get("crypto15m_indicator_detect", True):
        try:
            ind = await asyncio.wait_for(asset_indicators(asset), 4.0)
        except Exception:
            ind = {}
        out["macd"] = ind.get("macd")
        out["macdSignal"] = ind.get("macdSignal")
        out["macdHist"] = ind.get("macdHist")
        out["macdCross"] = ind.get("macdCross")
        out["rsi"] = ind.get("rsi")
        out["sigma1m"] = ind.get("sigma1m")
        # Trend / VWAP fields (Turbine strategy library vocabulary).
        out["vwap1h"] = ind.get("vwap1h")
        out["ema12"] = ind.get("ema12")
        out["sma20"] = ind.get("sma20")
        out["sma50"] = ind.get("sma50")
        out["priceVsVwapPct"] = ind.get("priceVsVwapPct")
        out["ema12VsSma20Pct"] = ind.get("ema12VsSma20Pct")
        out["ema1VsSma5Pct"] = ind.get("ema1VsSma5Pct")
        out["velocity1mPct"] = ind.get("velocity1mPct")
        out["change5mPct"] = ind.get("change5mPct")
        out["change15mPct"] = ind.get("change15mPct")
        # Spot-vs-strike settlement model (detection-only): P(up) under
        # Kalshi's real settlement rule (60s BRTI average). Inside the final
        # minute the Coinbase WS sampler supplies the prints already realized,
        # so the probability sharpens second by second while the market quote
        # lags. Recorded by the tick logger + exposed to the rule builder so
        # users can gate on `edgeNetCents >= X` once their data supports it.
        # Realized settlement prints: prefer Kalshi's own final-minute average
        # (the exact number, with its print count) over the Coinbase sampler.
        psum, pcount = cf_ws.settle_partial(asset, close_epoch)
        from_feed = _last_sources.get(asset) == "coinbase-ws" and kalshi_index.enabled(cfg)
        # How far Coinbase's price may stand from the index, where that was
        # measured: the model allows for it instead of taking the price for
        # the index. Never for the index itself.
        basis = (kalshi_index.basis_sd_bp(asset, now_epoch) or 0.0) if from_feed and pcount == 0 else 0.0
        if pcount == 0 and from_feed:
            # Kalshi's public series, when a value from inside this final
            # minute was read: the prints in so far, from the index itself.
            # Only for a coin priced from Coinbase's feed: the sum is completed
            # with that feed's samples, and beside a spot from anywhere else
            # (the index itself, in a Live account whose feed just came back)
            # the venue gap would no longer cancel.
            psum, pcount = kalshi_index.settle_partial(
                asset, close_epoch, now_epoch, spot_ws.samples(asset), spot_by) or (0.0, 0)
            if pcount:
                # The prints in the value read are the index's own: only the
                # rest of the minute carries the feed's distance from it.
                basis *= kalshi_index.open_share(asset, close_epoch)
        if pcount == 0:
            psum, pcount = spot_ws.window_partial(asset, close_epoch)
            psum /= spot_by
        out["settlePrints"] = pcount
        mp = settlement_up_prob(
            spot, ref, ind.get("sigma1m"), mins_left,
            partial_sum=psum, partial_count=pcount, basis_sd=basis / 1e4,
        )
        out["modelProb"] = round(mp, 4) if mp is not None else None
        out["edgeNetCents"] = model_edge_net_cents(
            mp, yes_ask if yes_ask else None, no_ask if no_ask else None,
        )
    return out


def _apply_cross_asset(assets: list[dict], now_epoch: float) -> None:
    """Compute timing + cross-asset correlation fields across the whole snapshot
    and inject them per-asset (optional rule-builder fields, never forced gates):

      hourUtc     current UTC hour 0-23 (also stamped on blank/errored assets)
      marketBias  market-wide directional lean = (#up - #down) / #withFavorite,
                  range -1..1; same for every asset (a breadth gauge)
      peersAgree  fraction of the OTHER favorited assets whose favorite matches
                  this asset's, range 0..1 — high = the pack agrees."""
    hour_utc = datetime.fromtimestamp(now_epoch, timezone.utc).hour
    weekday_utc = datetime.fromtimestamp(now_epoch, timezone.utc).weekday()
    favs = [a.get("favorite") for a in assets
            if a.get("hasMarket") and a.get("favorite") in ("up", "down")]
    n_up = favs.count("up")
    n_down = favs.count("down")
    total = n_up + n_down
    market_bias = round((n_up - n_down) / total, 4) if total else None

    for a in assets:
        a["hourUtc"] = hour_utc
        a["weekdayUtc"] = weekday_utc
        a["marketBias"] = market_bias
        a["peersAgree"] = None
        fav = a.get("favorite")
        if not a.get("hasMarket") or fav not in ("up", "down") or total <= 1:
            continue
        peers = total - 1
        same = (n_up - 1) if fav == "up" else (n_down - 1)
        a["peersAgree"] = round(same / peers, 4) if peers else None


_snapshot_cache: dict = {"at": 0.0, "data": None}
_SNAPSHOT_TTL = 3.0

# market ticker -> its event ticker, as Kalshi's list gave it. The index
# series is asked for by event (kalshi_index), and an asset has no field for it.
_event_of: dict[str, str] = {}


def _know_event(ticker: str, event: str) -> None:
    if len(_event_of) > 64:
        for old in list(_event_of)[:-16]:
            _event_of.pop(old, None)
    _event_of[ticker] = event


# A market is "still open" while its own price is between these: only then is
# a read of the index in the final minute worth its 160 KB. The market's price
# and not the model's: the model direction mode buys in the final minute when
# the MODEL is sure and the market is not, which is when a wrong coin price
# costs money.
_UNDECIDED = (0.03, 0.97)


def _index_fields(assets: list[dict], sources: dict, by: dict, cfg: dict, now_epoch: float) -> None:
    """Fill each coin's spotSource and index fields, and start the index reads
    that are due. Reads run in the background: nothing here waits."""
    on = kalshi_index.enabled(cfg)
    entry_min = _const(cfg, "time_delay_min")
    for a in assets:
        asset = a.get("asset")
        src = sources.get(asset)
        moved = by.get(asset, 1.0) != 1.0
        a["spotSource"] = None if src is None else (src + "+index" if moved else src)
        # The gap is of the Coinbase feed. Beside a price from anywhere else it
        # would describe a number the coin is not showing.
        if not on or src != "coinbase-ws":
            continue
        seen = kalshi_index.view(asset, now_epoch)
        a["indexAvg60Usd"], a["indexAgeSec"], a["spotVsIndexBp"] = seen["avg60"], seen["ageSec"], seen["gapBp"]
        # No read for the recorder alone (kalshi_index.touch says who counts).
        if not (a.get("hasMarket") and a.get("ticker") and kalshi_index.in_use()):
            continue
        p = a.get("upProb") if a.get("upProb") is not None else a.get("modelProb")
        kalshi_index.kick(
            asset, _event_of.get(a["ticker"]), a.get("minsLeft"), now_epoch, entry_min=entry_min,
            undecided=p is not None and _UNDECIDED[0] < p < _UNDECIDED[1],
            samples=len(spot_ws.samples(asset)))


# ticker -> (asset, close epoch) of every window we know to be running or about
# to. Kept until it closes: one failed fetch blanks a coin in the snapshot, and
# that used to drop its live market from the feed. NEVER read by anything that
# trades; entries only ever see the current window in the snapshot.
known_windows: dict[str, tuple[str, float]] = {}
_KEEP_AFTER_CLOSE_SEC = 5.0


def _know_window(ticker: str, asset: str, close_epoch: float) -> None:
    now = kalshi_auth.server_now()
    for old in [t for t, (_a, ce) in known_windows.items()
                if ce + _KEEP_AFTER_CLOSE_SEC <= now]:
        del known_windows[old]
    if close_epoch > now:
        known_windows[ticker] = (asset, close_epoch)


def active_tickers() -> set[str]:
    """The markets the WS layer subscribes, so entry/pairs decisions read live
    quotes and the tape has no holes: the current window of each asset, plus
    the next one from about a minute before it opens."""
    snap = _snapshot_cache.get("data") or {}
    now = kalshi_auth.server_now()
    return {
        a["ticker"] for a in snap.get("assets", [])
        if a.get("hasMarket") and a.get("ticker")
    } | {t for t, (_a, ce) in known_windows.items() if ce + _KEEP_AFTER_CLOSE_SEC > now}


_NEXT_LEAD_SEC = 75.0


def _next_unknown(now: float) -> tuple[float, list[dict]]:
    """(close of the windows about to open, the series we don't know it for)."""
    opens = (now // _QUARTER_SEC + 1) * _QUARTER_SEC
    close = opens + _QUARTER_SEC
    if opens - now > _NEXT_LEAD_SEC:
        return close, []
    known = {a for a, ce in known_windows.values() if ce == close}
    return close, [s for s in SERIES if s["asset"] not in known]


def next_windows_due() -> bool:
    return bool(_next_unknown(kalshi_auth.server_now())[1])


async def learn_next_windows() -> None:
    """Look up the windows about to open, one small public read per series, so
    the feed is subscribed before their first trade instead of ~40s into them.
    Kalshi lists them a day or more ahead."""
    close, missing = _next_unknown(kalshi_auth.server_now())
    for s in missing:
        data = await kalshi_api._pub_get(f"{kalshi_api.PUBLIC_BASE}/markets", params={
            "series_ticker": s["series"], "limit": 5,
            "min_close_ts": int(close) - 1, "max_close_ts": int(close) + 1,
        })
        for m in (data or {}).get("markets") or []:
            if m.get("ticker") and _parse_close_epoch(m.get("close_time") or "") == close:
                _know_window(m["ticker"], s["asset"], close)
                # Not through on_snapshot: that also stores a decision, and the
                # engine has made none about this market.
                if price_tape._enabled:
                    price_tape._markets.setdefault(
                        m["ticker"], price_tape._Market(s["asset"], close))


def active_market_meta() -> list[dict]:
    """Per-ticker metadata for the CURRENT 15m window from the last snapshot —
    what the HF recorder needs to stamp each sample without re-fetching:
    {ticker, asset, closeTime, minsLeft, strikeUsd, favorite}. Reads the same
    ~3s snapshot cache active_tickers() does."""
    snap = _snapshot_cache.get("data") or {}
    out = []
    for a in snap.get("assets", []):
        if not (a.get("hasMarket") and a.get("ticker")):
            continue
        out.append({
            "ticker": a["ticker"], "asset": a.get("asset"),
            "closeTime": a.get("closeTime"), "minsLeft": a.get("minsLeft"),
            "strikeUsd": a.get("strikeUsd"), "favorite": a.get("favorite"),
        })
    return out


# How long the Live pass waits for an order book it only needs when a coin's
# live ticker is quiet. The pass manages real positions right after the
# snapshot, and before this read existed nothing held that up. Kalshi answers
# in about 60 ms (slowest of 22: 122 ms, 2026-12-24); past this the coin shows
# the list price for this pass and nothing new is bought on it. A held real
# position asks for the book again with the same deadline when its own ticker
# is quiet (crypto15m_trader.real_quote). Paper has no real
# position and no other price, so it waits out the reader's full 3 s.
_LIVE_TOP_DEADLINE_SEC = 1.0


# The price levels a Paper snapshot asks for with each book, in the request it
# already makes. A paper order trades only with the contracts shown, so it has
# to see them: the best level alone "filled" 20 contracts where 2 were offered.
# The most Kalshi answers; whatever lies deeper is unknown and never filled
# from. Live keeps its one-level read (its orders meet the real book).
PAPER_BOOK_DEPTH = kalshi_api.BOOK_DEPTH_MAX

# ticker -> the last order book a snapshot read for it (with its levels). The
# asset a snapshot hands on has the best price and size only, and goes to the
# screen and the recorder: the levels stay here, for the paper order decided
# on that same read (crypto15m_trader.note_snapshot_books).
_book_reads: dict[str, dict] = {}


def _feed_sizes(ticker: str, yes_bid_cents, yes_ask_cents) -> tuple:
    """How many contracts stand at the ticker's bid and ask, from the feed's own
    order book (a local read, no request). The ticker has prices and no sizes,
    so a coin priced from the feed had none: a Paper account that switched on
    live Kalshi data lost the two sizes its scripts had from the book read
    (seen on the first real run, 2026-12-26). A size is given only when the
    book's best price IS the ticker's: the two arrive apart, and a size from
    another price is a number about nothing."""
    book = kalshi_ws.orderbook(ticker)
    if book is None or not (book["yes"] or book["no"]):
        return None, None
    top = kalshi_api._top_of(book, 0)

    def same(a, b) -> bool:
        return a is not None and b is not None and abs(float(a) - float(b)) < 0.05
    return (top["yes_bid_size"] if same(top["yes_bid_cents"], yes_bid_cents) else None,
            top["yes_ask_size"] if same(top["yes_ask_cents"], yes_ask_cents) else None)


def _keep_book_read(ticker: str, top: dict) -> None:
    if len(_book_reads) > 32:      # seven coins, one market each at a time
        for old in sorted(_book_reads, key=lambda t: _book_reads[t]["read_ms"])[:-8]:
            _book_reads.pop(old, None)
    _book_reads[ticker] = top


def book_read(ticker: str, read_ms) -> Optional[dict]:
    """The order book answer behind an asset's `quoteMs`, or None when it is
    not the one remembered (a newer read replaced it, or there was none)."""
    top = _book_reads.get(ticker)
    return top if top is not None and read_ms and top.get("read_ms") == read_ms else None


async def _read_top(ticker: str) -> Optional[dict]:
    if kalshi_auth.is_paper():
        # Paper's read comes with the levels its orders fill from: the reader
        # asks for PAPER_BOOK_DEPTH of them by itself in a Paper account.
        return await kalshi_api.fetch_top_of_book(ticker)
    return await kalshi_api.fetch_top_of_book(ticker, deadline_sec=_LIVE_TOP_DEADLINE_SEC)


async def snapshot(cfg: dict) -> dict:
    """Build the full monitor snapshot for all seven series, then inject the
    cross-asset fields. Cached ~3s so the executor poll, the recorder and the
    open Crypto tab SHARE one snapshot instead of each firing the full fan-out
    (incl. the new Hyperliquid indicator calls) — well inside the poll interval
    and a 15-min window, so the slight staleness is immaterial."""
    now_epoch = kalshi_auth.server_now()
    cached = _snapshot_cache.get("data")
    if cached is not None and (now_epoch - _snapshot_cache.get("at", 0.0)) < _SNAPSHOT_TTL:
        return cached
    _last_sources.clear()
    try:
        spots, spot_source = await fetch_spots()
    except Exception as e:
        logger.debug(f"crypto15m spot fetch failed: {e}")
        spots, spot_source = {}, "unavailable"
    spot_ok = bool(spots)
    sources = dict(_last_sources)
    # A coin priced from the Coinbase feed is moved onto Kalshi's index by the
    # gap measured between the two (kalshi_index.shift; 1.0 when there is no
    # clear, recent gap). The index itself (kalshi-cf) needs no moving, and a
    # polled price was never measured.
    by: dict[str, float] = {}
    try:
        if kalshi_index.enabled(cfg):
            by = {a: kalshi_index.shift(a, now_epoch) for a, src in sources.items()
                  if src == "coinbase-ws" and spots.get(a)}
    except Exception as e:      # an extra: a fault in it must not cost the pass its prices
        logger.debug(f"crypto15m index gap failed: {e}")
        by = {}
    spots = {a: (px / by[a] if a in by else px) for a, px in spots.items()}

    results = await asyncio.gather(
        *[_asset_snapshot(s, spots.get(s["asset"]), cfg, now_epoch, _read_top, by.get(s["asset"], 1.0))
          for s in SERIES],
        return_exceptions=True,
    )
    assets: list[dict] = []
    for s, r in zip(SERIES, results):
        assets.append(
            r if not isinstance(r, Exception)
            else _blank_asset(s, spots.get(s["asset"]), str(r))
        )

    _apply_cross_asset(assets, now_epoch)
    try:
        _index_fields(assets, sources, by, cfg, now_epoch)
    except Exception as e:      # an extra: a fault in it must not cost the pass its prices
        logger.debug(f"crypto15m index fields failed: {e}")
    try:
        # From memory: the reads run in their own task and no pass waits for one.
        outside_data.configure(cfg)
        outside_data.use_client(_get_spot_client)
        outside_data.kick(now_epoch)
        for a in assets:
            a.update(outside_data.values(a.get("asset"), now_epoch))
    except Exception as e:      # an extra, as above
        logger.debug(f"crypto15m outside data failed: {e}")

    # Stamped after the quotes are in hand, on the matching engine's clock: an earlier stamp
    # would let a replay act on a price before it was known.
    fetched_ms = latency.engine_now_ms()
    price_tape.on_snapshot(assets, fetched_ms, _parse_close_epoch, spot_source)
    for a in assets:
        close = _parse_close_epoch(a.get("closeTime") or "")
        if a.get("hasMarket") and a.get("ticker") and close is not None:
            _know_window(a["ticker"], a["asset"], close)

    result = {
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "fetchedMs": fetched_ms,
        "spotOk": spot_ok,
        "spotSource": spot_source,
        "hoursOk": hours_ok(cfg),
        "constants": {
            "timeDelayMin": _const(cfg, "time_delay_min"),
            "entryThreshold": _const(cfg, "entry_threshold"),
            "exitThreshold": _const(cfg, "exit_threshold"),
            "entryMax": _const(cfg, "entry_max"),
            "minDeltaPct": _const(cfg, "min_delta_pct"),
            "entryDiff": _const(cfg, "entry_diff"),
            "strictThreshold": bool(cfg.get("crypto15m_strict_threshold", True)),
            "directionMode": str(cfg.get("crypto15m_direction_mode", "favorite")),
            "entryStyle": str(cfg.get("crypto15m_entry_style", "maker")),
            "hoursStartUtc": int(cfg.get("crypto15m_hours_start_utc", 0) or 0),
            "hoursEndUtc": int(cfg.get("crypto15m_hours_end_utc", 24) or 24),
            "indicatorDetect": bool(cfg.get("crypto15m_indicator_detect", True)),
            "arbDetect": bool(cfg.get("crypto15m_arb_detect", True)),
            "useRules": bool(cfg.get("crypto15m_use_rules", False)),
        },
        "assets": assets,
    }
    _snapshot_cache["at"] = now_epoch
    _snapshot_cache["data"] = result
    return result
