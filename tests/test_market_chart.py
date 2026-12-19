"""Isolated tests for in-app live market charts (single stock, ETF, crypto spot only)."""
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app.market_data import cache as md_cache, providers as md_providers
from app.market_data.resolver import ResolvedMarketAsset


def _add_holding(client, **fields):
    item = {
        'account_id': None,
        'currency': 'USD',
        'symbol': 'QQQM',
        'value': '1000',
        'quantity': '5',
        'asset_type': 'etf',
        'market': 'US',
        'market_symbol': 'QQQM',
        'as_of': '2026-12-16T15:00:00+08:00',
        **fields,
    }
    resp = client.post('/api/manual-holdings/batch', json={'request_id': str(uuid4()), 'items': [item]})
    assert resp.status_code == 200, resp.text


def test_scope_validation_rejects_fund_and_unconfirmed(client):
    md_cache.chart_cache.clear()
    _add_holding(client, currency='CNY', symbol='000001', asset_type='fund', market='FUND_CN', market_symbol='000001')
    _add_holding(client, currency='USD', symbol='UNCONF', asset_type='other', market='', market_symbol='')

    r_fund = client.get('/api/market/chart?asset_key=fund:FUND_CN:CNY:000001&range=1d&interval=1m')
    assert r_fund.status_code == 422
    assert '场外基金' in r_fund.json()['detail']

    r_unconf = client.get('/api/market/chart?asset_key=unconfirmed:unassigned:USD:UNCONF&range=1d&interval=1m')
    assert r_unconf.status_code == 422

    r_bad_range = client.get('/api/market/chart?asset_key=stock:US:USD:QQQM&range=10y&interval=1d')
    assert r_bad_range.status_code == 422


def test_us_5d_prev_close_and_cache_owner_isolation(client, monkeypatch):
    md_cache.chart_cache.clear()
    _add_holding(client, symbol='QQQM', value='1000', quantity='5', cost='950')

    # Mock yfinance 5d bars spanning two trading days: prev day closes at 195.0, today has 199.0 and 200.0
    day1_close = int(datetime(2026, 12, 15, 20, 55, tzinfo=timezone.utc).timestamp())
    day2_t1 = int(datetime(2026, 12, 16, 20, 50, tzinfo=timezone.utc).timestamp())
    day2_t2 = int(datetime(2026, 12, 16, 20, 55, tzinfo=timezone.utc).timestamp())
    mock_bars = [
        {'time': day1_close, 'open': 194.0, 'high': 195.5, 'low': 193.5, 'close': 195.0, 'volume': 1000.0},
        {'time': day2_t1, 'open': 198.0, 'high': 199.5, 'low': 197.5, 'close': 199.0, 'volume': 1200.0},
        {'time': day2_t2, 'open': 199.0, 'high': 200.5, 'low': 198.8, 'close': 200.0, 'volume': 1500.0},
    ]
    monkeypatch.setattr(
        md_providers,
        '_fetch_yfinance_bars_for_symbol',
        lambda sym, tz, r, iv, cur=None: (mock_bars, '5m', Decimal('195.0'), '2026-12-16'),
    )

    resp = client.get('/api/market/chart?asset_key=stock:US:USD:QQQM&range=5d&interval=5m')
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['benchmark_price'] == '195'
    assert data['latest_price'] == '200'
    assert data['change'] == '5'
    assert Decimal(data['holding']['value']) == Decimal('1000')

    # Shared cache entry must NOT contain private holding or asset_key
    ckey = ('yfinance', 'US', 'etf', 'QQQM', 'USD', '5d', '5m', 'unadjusted')
    cached_public = md_cache.chart_cache.get_fresh(ckey)
    assert cached_public is not None
    assert 'holding' not in cached_public
    assert 'asset_key' not in cached_public

    # Upstream failure must fall back to stale cache without overwriting it
    md_cache.chart_cache._store[ckey].stored_at -= 999.0
    monkeypatch.setattr(
        md_providers,
        '_fetch_yfinance_bars_for_symbol',
        lambda sym, tz, r, iv, cur=None: (_ for _ in ()).throw(RuntimeError('upstream down')),
    )
    degraded = client.get('/api/market/chart?asset_key=stock:US:USD:QQQM&range=5d&interval=5m').json()
    assert degraded['degraded'] is True
    assert degraded['from_cache'] is True
    assert degraded['latest_price'] == '200'


def test_akshare_rate_limit_cooldown_and_yahoo_fallback(client, monkeypatch):
    md_cache.chart_cache.clear()
    md_providers._reset_akshare_cooldown()
    _add_holding(client, currency='CNY', symbol='600519', value='15000', quantity='10', asset_type='stock', market='CN_SH', market_symbol='600519')

    ak_calls = {'count': 0}

    def fail_ak(*args, **kwargs):
        ak_calls['count'] += 1
        raise RuntimeError('Push2RateLimitError: rate limited')

    mock_bars = [
        {'time': int(datetime(2026, 12, 16, 7, 0, tzinfo=timezone.utc).timestamp()), 'open': 1500.0, 'high': 1520.0, 'low': 1495.0, 'close': 1510.0, 'volume': 5000.0},
    ]
    monkeypatch.setattr(md_providers, '_fetch_akshare_bars', fail_ak)
    monkeypatch.setattr(
        md_providers,
        '_fetch_yfinance_bars_for_symbol',
        lambda sym, tz, r, iv, cur=None: (mock_bars, '1m', Decimal('1500.0'), '2026-12-16'),
    )

    r1 = client.get('/api/market/chart?asset_key=stock:CN_SH:CNY:600519.SS&range=1d&interval=1m')
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert ak_calls['count'] == 1
    assert 'Yahoo Finance 备源' in d1['source']
    assert '600519.SS' in d1['source']
    assert '限流' in d1['delay_label']

    # Second force-refresh call during cooldown must NOT hit AKShare again!
    r2 = client.get('/api/market/chart?asset_key=stock:CN_SH:CNY:600519.SS&range=1d&interval=1m&refresh=true')
    assert r2.status_code == 200
    assert ak_calls['count'] == 1
    md_providers._reset_akshare_cooldown()


def test_okx_pagination_and_trimming(monkeypatch):
    fixed_now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(md_providers, 'now', lambda: fixed_now)

    pages_requested = []

    def fake_okx_get(url: str, timeout: int = 8):
        if '/market/ticker' in url:
            return {'code': '0', 'data': [{'last': '180.5', 'open24h': '175.0', 'ts': str(int(fixed_now.timestamp() * 1000))}]}
        pages_requested.append(url)
        # Return 300 1m bars per page going backwards from `after`
        end_ms = int(fixed_now.timestamp() * 1000)
        if 'after=' in url:
            end_ms = int(url.split('after=')[1].split('&')[0]) - 60_000
        rows = []
        for i in range(300):
            ts_ms = end_ms - i * 60_000
            rows.append([str(ts_ms), '180', '181', '179', '180.5', '100'])
        return {'code': '0', 'data': rows}

    monkeypatch.setattr(md_providers, '_http_get_json', fake_okx_get)

    resolved = ResolvedMarketAsset(
        asset_key='crypto:CRYPTO:USDT:SOL',
        symbol='SOL',
        asset_type='crypto',
        market='CRYPTO',
        currency='USDT',
        timezone='Asia/Shanghai',
        provider='okx',
        provider_symbol='SOL-USDT',
        benchmark_kind='rolling_24h',
        holding_value='1000',
        holding_quantity='5',
        holding_avg_cost='150',
        holding_cost_is_estimated=False,
        holding_as_of=None,
    )
    bars, iv, prev_close, _ = md_providers._fetch_okx_bars(resolved, '1d', '1m')
    assert iv == '1m'
    assert prev_close == Decimal('175.0')
    assert len(pages_requested) >= 5
    # Trimmed to exact 24h window (~1440-1441 bars), strictly ascending
    assert 1430 <= len(bars) <= 1445
    assert all(bars[i]['time'] < bars[i + 1]['time'] for i in range(len(bars) - 1))


def test_yfinance_ms_string_time_and_daily_business_day_dedup():
    from app.market_data.router import is_valid_yfinance_ws_message, parse_epoch_seconds

    assert parse_epoch_seconds('1797400000000') == 1797400000
    assert parse_epoch_seconds(1797400000000) == 1797400000
    assert parse_epoch_seconds('bad') is None

    # Valid regular market message with millisecond string time
    ok, ts = is_valid_yfinance_ws_message(
        {'id': 'QQQM', 'time': '1797400000000', 'market_hours': 'REGULAR_MARKET', 'price': 260.5},
        'QQQM',
        0,
    )
    assert ok is True and ts == 1797400000

    # Reject wrong symbol, off-hours, and out-of-order timestamps
    assert is_valid_yfinance_ws_message({'id': 'AAPL', 'time': '1797400060000', 'market_hours': 'REGULAR_MARKET'}, 'QQQM', ts)[0] is False
    assert is_valid_yfinance_ws_message({'id': 'QQQM', 'time': '1797400060000', 'market_hours': 'PRE_MARKET'}, 'QQQM', ts)[0] is False
    assert is_valid_yfinance_ws_message({'id': 'QQQM', 'time': '1797399900000', 'market_hours': 'REGULAR_MARKET'}, 'QQQM', ts)[0] is False

    # Daily bars deduplicated by market trading date YYYY-MM-DD
    daily = md_providers.validate_and_sort_bars([
        {'time': '2026-12-16', 'open': 10, 'high': 12, 'low': 9, 'close': 11, 'volume': 100},
        {'time': '2026-12-16', 'open': 10, 'high': 13, 'low': 9, 'close': 12, 'volume': 150},
        {'time': '2026-12-15', 'open': 9, 'high': 11, 'low': 8, 'close': 10, 'volume': 90},
    ], daily=True)
    assert [b['time'] for b in daily] == ['2026-12-15', '2026-12-16']
    assert daily[1]['close'] == 12.0


def test_snapshot_preserves_degraded_flag_and_does_not_cache_as_fresh(monkeypatch):
    md_cache.snapshot_cache.clear()
    resolved = ResolvedMarketAsset(
        asset_key='stock:US:USD:AAPL',
        symbol='AAPL',
        asset_type='stock',
        market='US',
        currency='USD',
        timezone='America/New_York',
        provider='yfinance',
        provider_symbol='AAPL',
        benchmark_kind='prev_close',
        holding_value='1000',
        holding_quantity='5',
        holding_avg_cost='200',
        holding_cost_is_estimated=False,
        holding_as_of=None,
    )
    monkeypatch.setattr(
        md_providers,
        'get_chart_payload',
        lambda res, r, iv, force_refresh=False: {
            'latest_price': '201.5',
            'benchmark_price': '200',
            'as_of': '2026-12-16T20:00:00+00:00',
            'source': 'Yahoo Finance',
            'delay_label': '缓存',
            'degraded': True,
            'from_cache': True,
            'stale_reason': 'outage',
        },
    )
    snap = md_providers.get_snapshot_payload(resolved)
    assert snap['degraded'] is True
    assert snap['from_cache'] is True
    assert snap['stale_reason'] == 'outage'
    assert md_cache.snapshot_cache.get_fresh(('snap', 'yfinance', 'US', 'AAPL', 'USD')) is None


def test_closed_market_uses_official_daily_close_and_keeps_last_minute_distinct(client, monkeypatch):
    md_cache.chart_cache.clear()
    _add_holding(client, symbol='AMZN', value='2500', quantity='10', asset_type='stock', market='US', market_symbol='AMZN')

    monkeypatch.setattr(md_providers, '_market_status_info', lambda res: ('closed', '休市'))
    mock_bars = [
        {'time': int(datetime(2026, 12, 16, 20, 59, tzinfo=timezone.utc).timestamp()), 'open': 250.0, 'high': 250.2, 'low': 249.9, 'close': 250.08999633789062, 'volume': 900.0},
    ]
    monkeypatch.setattr(
        md_providers,
        '_fetch_yfinance_bars_for_symbol',
        lambda sym, tz, r, iv, cur=None: (mock_bars, '1m', Decimal('248.00'), '2026-12-16', Decimal('250.29')),
    )

    resp = client.get('/api/market/chart?asset_key=stock:US:USD:AMZN&range=1d&interval=1m')
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['price_basis'] == 'official_close'
    assert data['official_close'] == '250.29'
    assert data['latest_price'] == '250.29'
    assert data['last_minute_price'] == '250.09'
    assert data['change'] == '2.29'


def test_should_emit_bar_from_snapshot_blocks_closed_lunch_and_degraded():
    from app.market_data.router import should_emit_bar_from_snapshot

    assert should_emit_bar_from_snapshot({'market_state': 'open', 'degraded': False, 'price': '250.5'}) is True
    assert should_emit_bar_from_snapshot({'market_state': 'closed', 'degraded': False, 'price': '250.29'}) is False
    assert should_emit_bar_from_snapshot({'market_state': 'lunch', 'degraded': False, 'price': '1500.0'}) is False
    assert should_emit_bar_from_snapshot({'market_state': 'open', 'degraded': True, 'price': '250.5'}) is False
    assert should_emit_bar_from_snapshot({'market_state': 'open', 'degraded': False, 'price': None}) is False


def test_okx_ticker_validation_same_pair_quote_and_monotonic():
    import json
    from app.market_data.router import parse_okx_ticker_message

    assert parse_okx_ticker_message('pong', 'SOL-USDT', 0) is None
    # Reject wrong pair, wrong quote, non-spot, non-positive price
    bad_pair = json.dumps({'arg': {'channel': 'tickers', 'instId': 'BTC-USDT'}, 'data': [{'instType': 'SPOT', 'instId': 'BTC-USDT', 'last': '90000', 'ts': '1797493300000'}]})
    assert parse_okx_ticker_message(bad_pair, 'SOL-USDT', 0) is None
    bad_quote = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDC'}, 'data': [{'instType': 'SPOT', 'instId': 'SOL-USDC', 'last': '56.2', 'ts': '1797493300000'}]})
    assert parse_okx_ticker_message(bad_quote, 'SOL-USDT', 0) is None
    bad_swap = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'}, 'data': [{'instType': 'SWAP', 'instId': 'SOL-USDT', 'last': '56.2', 'ts': '1797493300000'}]})
    assert parse_okx_ticker_message(bad_swap, 'SOL-USDT', 0) is None

    good = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'}, 'data': [{'instType': 'SPOT', 'instId': 'SOL-USDT', 'last': '56.25', 'open24h': '55.00', 'ts': '1797493300000'}]})
    parsed = parse_okx_ticker_message(good, 'SOL-USDT', 0)
    assert parsed is not None
    assert parsed['price'] == Decimal('56.25')
    assert parsed['prev_close'] == Decimal('55.00')

    # Out-of-order older timestamp must be dropped
    older = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'}, 'data': [{'instType': 'SPOT', 'instId': 'SOL-USDT', 'last': '56.10', 'open24h': '55.00', 'ts': '1797493200000'}]})
    assert parse_okx_ticker_message(older, 'SOL-USDT', parsed['ts_ms']) is None


def test_okx_ws_443_primary_failover_and_clean_release(monkeypatch):
    import asyncio
    import importlib
    import json
    import websockets
    md_router = importlib.import_module('app.market_data.router')

    assert md_router.OKX_WS_ENDPOINTS[0][0] == 'wss://ws.okx.com:443/ws/v5/public'
    assert md_router.OKX_WS_ENDPOINTS[1][0] == 'wss://ws.okx.com:8443/ws/v5/public'

    attempted_urls = []
    closed_flag = {'closed': False}

    class FakeWS:
        def __init__(self, msgs):
            self._msgs = list(msgs)
            self.sent = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            closed_flag['closed'] = True

        async def send(self, payload):
            self.sent.append(payload)

        async def recv(self):
            if self._msgs:
                return self._msgs.pop(0)
            await asyncio.sleep(5)
            return 'pong'

    class FakeReq:
        def __init__(self):
            self.checks = 0
            self.disconnected = False

        async def is_disconnected(self):
            self.checks += 1
            return self.disconnected

    def fake_connect(url, **kwargs):
        attempted_urls.append(url)
        if ':443/' in url:
            raise ConnectionResetError('simulated 443 drop')
        ticker_msg = json.dumps({
            'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'},
            'data': [{'instType': 'SPOT', 'instId': 'SOL-USDT', 'last': '56.31', 'open24h': '55.10', 'ts': '1797493320000'}],
        })
        return FakeWS([ticker_msg])

    monkeypatch.setattr(websockets, 'connect', fake_connect)

    resolved = ResolvedMarketAsset(
        asset_key='crypto:CRYPTO:USDT:SOL',
        symbol='SOL',
        asset_type='crypto',
        market='CRYPTO',
        currency='USDT',
        timezone='Asia/Shanghai',
        provider='okx',
        provider_symbol='SOL-USDT',
        benchmark_kind='rolling_24h',
        holding_value='100',
        holding_quantity='2',
        holding_avg_cost='50',
        holding_cost_is_estimated=False,
        holding_as_of=None,
    )

    async def run():
        req = FakeReq()
        events = []
        async for ev in md_router._stream_okx_ws(req, resolved, '1m'):
            events.append(ev)
            if ev.startswith('event: bar'):
                req.disconnected = True
                break
        return events

    events = asyncio.run(run())
    assert attempted_urls == [
        'wss://ws.okx.com:443/ws/v5/public',
        'wss://ws.okx.com:8443/ws/v5/public',
    ]
    assert any('"mode": "reconnecting"' in e for e in events)
    assert any('"mode": "websocket"' in e and '"endpoint": "8443"' in e for e in events)
    assert any(e.startswith('event: quote') and '"price": "56.31"' in e for e in events)
    assert any(e.startswith('event: bar') and '"interval": "1m"' in e for e in events)
    assert closed_flag['closed'] is True
    assert md_router.active_ws_connections == 0


def test_okx_strict_missing_pair_ts_and_absolute_pong_deadline(monkeypatch):
    import asyncio
    import importlib
    import json
    import websockets
    md_router = importlib.import_module('app.market_data.router')

    # Missing instId must be rejected
    missing_pair = json.dumps({'data': [{'instType': 'SPOT', 'last': '56.25', 'ts': '1797493300000'}]})
    assert md_router.parse_okx_ticker_message(missing_pair, 'SOL-USDT', 0) is None
    # Missing or invalid timestamp must be rejected (never fabricate now())
    missing_ts = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'}, 'data': [{'instType': 'SPOT', 'instId': 'SOL-USDT', 'last': '56.25'}]})
    assert md_router.parse_okx_ticker_message(missing_ts, 'SOL-USDT', 0) is None
    bad_ts = json.dumps({'arg': {'channel': 'tickers', 'instId': 'SOL-USDT'}, 'data': [{'instType': 'SPOT', 'instId': 'SOL-USDT', 'last': '56.25', 'ts': 'not-a-ts'}]})
    assert md_router.parse_okx_ticker_message(bad_ts, 'SOL-USDT', 0) is None

    # Continuous pong / invalid frames must still trigger absolute no_data_timeout_sec deadline
    class PongFloodWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def send(self, payload):
            return None

        async def recv(self):
            await asyncio.sleep(0.02)
            return 'pong'

    class FakeReq:
        async def is_disconnected(self):
            return False

    monkeypatch.setattr(websockets, 'connect', lambda *a, **kw: PongFloodWS())

    resolved = ResolvedMarketAsset(
        asset_key='crypto:CRYPTO:USDT:SOL',
        symbol='SOL',
        asset_type='crypto',
        market='CRYPTO',
        currency='USDT',
        timezone='Asia/Shanghai',
        provider='okx',
        provider_symbol='SOL-USDT',
        benchmark_kind='rolling_24h',
        holding_value=None,
        holding_quantity=None,
        holding_avg_cost=None,
        holding_cost_is_estimated=False,
        holding_as_of=None,
    )

    async def run_deadline():
        try:
            async for _ in md_router._stream_okx_ws_endpoint(
                FakeReq(),
                resolved,
                '1m',
                'wss://ws.okx.com:443/ws/v5/public',
                '443',
                silence_ping_sec=0.5,
                no_data_timeout_sec=0.08,
            ):
                pass
        except TimeoutError:
            return True
        return False

    assert asyncio.run(run_deadline()) is True
    assert md_router.active_ws_connections == 0
