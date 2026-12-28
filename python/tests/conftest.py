import pytest

import kalshi_auth


@pytest.fixture(autouse=True)
def _reset_server_offset():
    """server_now() is local time + measured Kalshi offset; clock-sync tests
    set the offset and would silently skew every close-time guard in later
    tests. Pin it to zero around each test."""
    old = kalshi_auth._server_offset_ms
    kalshi_auth._server_offset_ms = 0
    yield
    kalshi_auth._server_offset_ms = old


@pytest.fixture(autouse=True)
def _live_scope_unless_a_test_says_paper():
    """The backend starts in Paper (kalshi_auth.DEFAULT_ENV) — test_paper_mode
    pins that. Most engine tests exercise the LIVE order path with Kalshi
    mocked out, so each test starts in the production scope and a paper test
    switches to paper itself. Restored afterwards so no test leaks its scope
    into the next."""
    old = kalshi_auth._current_env
    kalshi_auth._current_env = kalshi_auth.PRODUCTION
    yield
    kalshi_auth._current_env = old


@pytest.fixture(autouse=True)
def _balance_reads_fine(monkeypatch):
    """The 15m engine sends no real order while the balance can't be read, and
    here Kalshi never answers. The tests of that rule put the real check back."""
    import trader
    monkeypatch.setattr(trader, "balance_is_recent", lambda _cfg, _env: True)


@pytest.fixture(autouse=True)
def _latency_file_is_a_temp_one(tmp_path, monkeypatch):
    """Order tests go through the path that times real orders. Their samples
    must not land in the developer's own order-speed file."""
    import latency
    monkeypatch.setattr(latency, "_path", lambda: tmp_path / "latency.json")
    monkeypatch.setattr(latency, "_testing", False)
    # Server times one test collected would decide the next one's clock.
    import kalshi_auth
    kalshi_auth._date_bounds.clear()
    monkeypatch.setattr(kalshi_auth, "_server_offset_ms", 0)
    latency._feed.clear()
    yield
    latency._feed.clear()


@pytest.fixture(autouse=True)
def _fresh_paper_price_memory():
    """crypto15m_trader keeps the last order book top per ticker for 2 s. Tests
    share tickers and run within 2 s of each other."""
    import crypto15m_trader
    crypto15m_trader._paper_books.clear()
    crypto15m_trader._paper_book_failed.clear()
    crypto15m_trader._snapshot_missed_books.clear()
    crypto15m_trader._paper_met.clear()
    crypto15m_trader._paper_trade_cursor.clear()
    crypto15m_trader._paper_trade_reads.clear()
    crypto15m_trader._paper_trades_failed_at = 0.0
    yield
    crypto15m_trader._paper_books.clear()
    crypto15m_trader._paper_book_failed.clear()
    crypto15m_trader._snapshot_missed_books.clear()
    crypto15m_trader._paper_met.clear()
    crypto15m_trader._paper_trade_cursor.clear()
    crypto15m_trader._paper_trade_reads.clear()
    crypto15m_trader._paper_trades_failed_at = 0.0


@pytest.fixture(autouse=True)
def _no_order_book_read_from_the_real_kalshi(monkeypatch):
    """A held REAL 15m position now reads Kalshi's order book when its ticker
    is quiet (crypto15m_trader.real_quote), before the market page. Tests
    written before that hand the engine a page only, and each would ask the
    real Kalshi for the book of a made-up ticker. Here that read answers "could
    not be read", so those tests keep testing what they were written for: the
    page as the last resort. A test with its own Kalshi (it replaces
    fetch_top_of_book, or the public client under it) is not touched."""
    import kalshi_api
    real_reader, real_client = kalshi_api.fetch_top_of_book, kalshi_api._get_pub_client

    async def _top(ticker, **kw):
        if kalshi_api._get_pub_client is real_client:
            return None
        return await real_reader(ticker, **kw)
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)


@pytest.fixture(autouse=True)
def _no_trade_list_read_from_the_real_kalshi(monkeypatch):
    """A waiting paper order with sellers under its limit reads Kalshi's public
    trades (crypto15m_trader._traded_through). A made-up ticker has none: here
    the list answers empty, so such an order gets what its test's book shows.
    A test with its own Kalshi (it replaces fetch_trades_since, or the public
    client under it) is not touched."""
    import kalshi_api
    real_reader, real_client = kalshi_api.fetch_trades_since, kalshi_api._get_pub_client

    async def _trades(ticker, since_sec, pages=2):
        if kalshi_api._get_pub_client is real_client:
            return []
        return await real_reader(ticker, since_sec, pages)
    monkeypatch.setattr(kalshi_api, "fetch_trades_since", _trades)


@pytest.fixture(autouse=True)
def _fresh_paper_book_memory():
    """paper_exchange remembers, per ticker, which book it last applied and
    how much of each real level paper orders already took. Tests reuse
    tickers, so one test's memory must not gate the next one's fills."""
    import paper_exchange
    paper_exchange._last_applied.clear()
    paper_exchange._consumed.clear()
    yield
    paper_exchange._last_applied.clear()
    paper_exchange._consumed.clear()


@pytest.fixture(autouse=True)
def _fresh_agent_rate_buckets():
    """Each agent has its own per-minute bucket. Fixtures clear the shared
    `_hits`; a whole suite of Default-agent calls inside one minute must not
    trip a later test's rate limit through the per-agent one."""
    import sys
    m = sys.modules.get("mcp_server")
    if m is not None:
        m._agent_hits.clear()
    yield


@pytest.fixture(autouse=True)
def _no_series_fee_read_from_the_real_kalshi(monkeypatch):
    """The ticket, a Paper order and an agent's vet now read the series'
    record for its fee (kalshi_fees.learn). A made-up ticker has none: here
    that read answers "not read", so a test gets Kalshi's general fee, as it
    always did. A test with its own Kalshi (it replaces fetch_series, the
    public client or the public GET under it) is not touched. What one test
    learned is forgotten before the next."""
    import kalshi_api
    import kalshi_fees
    kalshi_fees.reset()
    real_reader, real_client, real_get = (
        kalshi_api.fetch_series, kalshi_api._get_pub_client, kalshi_api._pub_get)

    async def _series(series_ticker):
        if kalshi_api._get_pub_client is real_client and kalshi_api._pub_get is real_get:
            return None
        return await real_reader(series_ticker)
    monkeypatch.setattr(kalshi_api, "fetch_series", _series)
    yield
    kalshi_fees.reset()


@pytest.fixture(autouse=True)
def _no_outside_data_read_from_the_real_host(monkeypatch):
    """Every 15m snapshot starts the futures-market read (outside_data.kick),
    and a snapshot built in a test would ask the real host. Here the read is
    never started and nothing is remembered from one test to the next; the
    tests of outside_data put the real kick back."""
    import outside_data
    outside_data.reset()
    monkeypatch.setattr(outside_data, "kick", lambda now=None: None)
    yield
    outside_data.reset()
