"""N4 tests: macro regime indicators (^VIX/^TNX/DX-Y.NYB), local macro calendar (FOMC/CPI/PCE/NFP),
CN domestic fund allowlisted disclosures (zero JS execution + A5 look-through), and crypto spot context."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))

from app import db, main, news_events as ne, news_sources as ns, pnl_calendar
from app.analytics import price_evidence as pe
from app.db import ProfileRefreshState, Session
from app.outbound_http import OutboundHttpError
from test_news_desk import batch, holding


@pytest.fixture
def client(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return TestClient(main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000))


def test_n4_macro_indicators_units_percentiles_stale_and_zero_network_read(client, monkeypatch):
    """^VIX, ^TNX, DX-Y.NYB: distinct units, 250d percentile, stale marking, ETF flows disabled, zero-network GET."""
    today = pnl_calendar.bj_today()

    def fake_fetch_bars(symbol: str, *, market: str, date_from: date, date_to: date, currency: str):
        bars: list[pe.PriceBarRecord] = []
        if symbol == '^VIX':
            # 25 fresh daily bars, values 14.0 .. 26.0 (latest 20.0 -> ~52% percentile)
            for i in range(25):
                d = today - timedelta(days=25 - i)
                val = Decimal('14') + Decimal(i) * Decimal('0.5')
                if i == 24:
                    val = Decimal('20')
                bars.append(
                    pe.PriceBarRecord(
                        market='US', symbol='^VIX', trading_date=d, business_date_bj=d,
                        price_basis='unadjusted_close', source='yahoo', close_price=val, currency='USD',
                    )
                )
        elif symbol == '^TNX':
            # 25 stale bars ending 10 days ago (yield_pct 3.80 .. 4.40) + 1 out-of-range bogus bar (999)
            for i in range(25):
                d = today - timedelta(days=35 - i)
                val = Decimal('3.80') + Decimal(i) * Decimal('0.025')
                bars.append(
                    pe.PriceBarRecord(
                        market='US', symbol='^TNX', trading_date=d, business_date_bj=d,
                        price_basis='unadjusted_close', source='yahoo', close_price=val, currency='USD',
                    )
                )
            bars.append(
                pe.PriceBarRecord(
                    market='US', symbol='^TNX', trading_date=today, business_date_bj=today,
                    price_basis='unadjusted_close', source='yahoo', close_price=Decimal('999'), currency='USD',
                )
            )
        elif symbol == 'DX-Y.NYB':
            # Only 10 bars (< 20 min samples) -> available, but percentile stays None!
            for i in range(10):
                d = today - timedelta(days=10 - i)
                bars.append(
                    pe.PriceBarRecord(
                        market='US', symbol='DX-Y.NYB', trading_date=d, business_date_bj=d,
                        price_basis='unadjusted_close', source='yahoo', close_price=Decimal('103.5'), currency='USD',
                    )
                )
        return bars

    monkeypatch.setattr(pe, 'fetch_yahoo_daily_bars', fake_fetch_bars)
    ref = client.post('/api/news/macro/indicators/refresh')
    assert ref.status_code == 200, ref.text

    # Strict zero external network requests on GET!
    def forbid_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request during read: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_outbound)
    r = client.get('/api/news/macro/indicators')
    assert r.status_code == 200, r.text
    data = r.json()
    assert data['auto_fetch_enabled'] is False
    assert data['etf_flows_status'] == 'not_enabled'
    assert '不作情绪指令' in data['disclaimer']

    by_sym = {it['symbol']: it for it in data['items']}
    assert by_sym['^VIX']['unit'] == 'index_points'
    assert by_sym['^VIX']['available'] is True
    assert by_sym['^VIX']['is_stale'] is False
    assert by_sym['^VIX']['percentile'] is not None
    assert by_sym['^VIX']['sample_count'] == 25

    assert by_sym['^TNX']['unit'] == 'yield_pct'
    assert by_sym['^TNX']['is_stale'] is True
    assert '已超过' in by_sym['^TNX']['stale_note']
    # Out-of-range 999 bar was rejected!
    assert Decimal(by_sym['^TNX']['latest_value']) < Decimal('10')

    assert by_sym['DX-Y.NYB']['unit'] == 'index_points'
    assert by_sym['DX-Y.NYB']['available'] is True
    assert by_sym['DX-Y.NYB']['percentile'] is None
    assert by_sym['DX-Y.NYB']['sample_count'] == 10


def test_n4_macro_calendar_reschedule_cancel_untraceable_expected_and_sync(client, tmp_path, monkeypatch):
    """Macro calendar supports rescheduling/cancellation, drops untraceable expected_value,
    preserves first_release_value separately from revised_value, and syncs locally with 0 network."""
    # 1. Verify bundled data/macro_calendar.json loads cleanly with all 4 series
    def forbid_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_outbound)
    bundled = client.get('/api/news/macro/calendar')
    assert bundled.status_code == 200
    series_found = {it['series'] for it in bundled.json()['items']}
    assert series_found == {'FOMC', 'CPI', 'PCE', 'NFP'}

    # 2. Verify custom calendar edge cases: untraceable expected, rescheduled, cancelled, revised
    custom_cal = tmp_path / 'macro_cal_test.json'
    uid_tag = uuid4().hex[:8]
    custom_cal.write_text(
        json.dumps(
            {
                'schema_version': 1,
                'updated_at': '2026-12-27T00:00:00Z',
                'maintenance_note': 'test',
                'events': [
                    {
                        'event_key': f'macro:cpi:test-rev-{uid_tag}',
                        'series': 'CPI',
                        'title': 'Test CPI Revised With Untraceable Consensus',
                        'source': 'BLS',
                        'source_url': 'https://www.bls.gov/cpi/',
                        'timezone': 'America/New_York',
                        'scheduled_at': '2026-12-10T08:30:00-05:00',
                        'published_at': '2026-12-10T08:30:00-05:00',
                        'status': 'revised',
                        'first_release_value': '2.6',
                        'first_release_source_url': 'https://www.bls.gov/news.release/archives/cpi_12102026.htm',
                        'revised_value': '2.7',
                        'revised_at': '2026-12-20T08:30:00-05:00',
                        'revised_source_url': 'https://www.bls.gov/news.release/archives/cpi_12202026.htm',
                        'previous_value': '2.5',
                        'previous_source_url': 'https://www.bls.gov/news.release/archives/cpi_11122026.htm',
                        'expected_value': '2.4',  # Missing expected_source & URL -> MUST be stripped!
                        'expected_source': None,
                        'expected_source_url': None,
                        'unit': '%',
                        'standard_exposures': ['us_inflation', 'us_rates'],
                    },
                    {
                        'event_key': f'macro:pce:test-resched-{uid_tag}',
                        'series': 'PCE',
                        'title': 'Test PCE Rescheduled',
                        'source': 'BEA',
                        'source_url': 'https://www.bea.gov/news/schedule',
                        'timezone': 'America/New_York',
                        'scheduled_at': '2027-01-30T08:30:00-05:00',
                        'original_scheduled_at': '2027-01-29T08:30:00-05:00',
                        'reschedule_reason': 'Official calendar update',
                        'published_at': None,
                        'status': 'rescheduled',
                        'unit': '%',
                        'standard_exposures': ['us_inflation'],
                    },
                    {
                        'event_key': f'macro:nfp:test-cancel-{uid_tag}',
                        'series': 'NFP',
                        'title': 'Test NFP Cancelled Special Release',
                        'source': 'BLS',
                        'source_url': 'https://www.bls.gov/schedule/news_release/empsit.htm',
                        'timezone': 'America/New_York',
                        'scheduled_at': '2026-12-15T08:30:00-05:00',
                        'cancel_reason': 'Release withdrawn',
                        'status': 'cancelled',
                        'unit': '万人',
                        'standard_exposures': ['us_rates'],
                    },
                ],
            }
        ),
        encoding='utf-8',
    )

    _sv, _u, _n, items = ns.load_macro_calendar(calendar_path=custom_cal)
    by_key = {it.event_key: it for it in items}
    rev_item = by_key[f'macro:cpi:test-rev-{uid_tag}']
    assert rev_item.first_release_value == '2.6'
    assert rev_item.revised_value == '2.7'
    assert rev_item.expected_value is None  # Untraceable expected stripped!
    assert any('预期值缺少' in w for w in rev_item.warnings)

    resched_item = by_key[f'macro:pce:test-resched-{uid_tag}']
    assert resched_item.status == 'rescheduled'
    assert resched_item.original_scheduled_at == '2027-01-29T08:30:00-05:00'

    # Sync locally into N1 events (idempotent, zero network)
    with Session.begin() as s:
        st1 = ns.sync_macro_calendar_to_events(s, calendar_path=custom_cal)
        assert st1['synced_events'] == 3
        assert st1['created_events'] == 3
        st2 = ns.sync_macro_calendar_to_events(s, calendar_path=custom_cal)
        assert st2['created_events'] == 0

    # Verify cancelled event became `retracted` and revised event kept original_value='2.6' & revised_value='2.7'
    all_ev = client.get('/api/news/events?view=all&limit=50').json()['items']
    ev_rev = next(e for e in all_ev if e['event_key'] == f'macro:cpi:test-rev-{uid_tag}')
    ev_can = next(e for e in all_ev if e['event_key'] == f'macro:nfp:test-cancel-{uid_tag}')
    assert ev_rev['status'] == 'revised'
    assert ev_can['status'] == 'retracted'
    det = client.get(f'/api/news/events/{ev_rev["id"]}').json()
    assert det['value_records'][0]['original_value'] == '2.6'
    assert det['value_records'][0]['revised_value'] == '2.7'


def test_n4_cn_funds_allowlist_no_js_execution_and_a5_lookthrough(client, monkeypatch):
    """CN funds: parses allowlisted 4 disclosure types without executing JS, drops intraday A-share gossip,
    handles format_changed safely with CSRC manual fallback, and surfaces A5 look-through companies."""
    assert batch(
        client,
        holding(currency='CNY', symbol='009001', value='10000', asset_type='fund', market='FUND_CN'),
    ).status_code == 200
    hv = client.get('/api/dashboard/all').json()['holding_view']
    fund_key = next(a['key'] for a in hv['assets'] if a['symbol'] == '009001')

    # Bind profile for 009001
    up = client.post(
        '/api/instruments/profiles',
        json={
            'rows': [
                {
                    'client_row_id': 'cn-fund-1',
                    'asset_key': fund_key,
                    'display_name': '测试联接基金A',
                    'asset_type': 'fund',
                    'market': 'FUND_CN',
                    'currency': 'CNY',
                    'raw_symbol': '009001',
                    'canonical_code': '009001',
                    'source': 'manual',
                    'manual_name': True,
                }
            ]
        },
    )
    assert up.status_code == 200
    prof_id = up.json()['results'][0]['profile']['id']

    # Import A5 look-through disclosure: 009001 -> underlying company 600519.SS (12%)
    imp = client.post(
        '/api/analytics/constituents/import',
        json={
            'parent_key': fund_key,
            'report_date': '2026-09-30',
            'disclosed_at': '2026-10-25T12:00:00Z',
            'source': 'cn_fund_q3_report',
            'items': [
                {
                    'parent_key': fund_key,
                    'child_key': 'stock:CN_SH:CNY:600519.SS',
                    'child_symbol': '600519.SS',
                    'child_name': '贵州茅台',
                    'weight': '0.12',
                }
            ],
        },
    )
    assert imp.status_code == 200

    # Mock fundf10 response containing JS wrapper + <script> injection + 3 allowlisted notices + 1 A-share topic flash
    mock_html_js = (
        'var apidata={ content:"<table>'
        '<script>evil_js_must_never_run()</script>'
        '<tr><td><a href=\\"https://fundf10.eastmoney.com/jjgg_009001.html\\">关于测试联接基金A 2026年度分红公告</a></td><td>2026-12-10</td></tr>'
        '<tr><td><a href=\\"https://fundf10.eastmoney.com/jjgg_009001.html\\">关于暂停大额申购（限购）业务的公告</a></td><td>2026-12-12</td></tr>'
        '<tr><td><a href=\\"https://fundf10.eastmoney.com/jjgg_009001.html\\">2026年第三季度报告</a></td><td>2026-10-25</td></tr>'
        '<tr><td><a href=\\"https://fundf10.eastmoney.com/jjgg_009001.html\\">A股盘中题材快讯：某某概念异动拉升</a></td><td>2026-12-15</td></tr>'
        '</table>" };'
    )
    monkeypatch.setattr(ns, 'fetch_fundf10_disclosures_raw', lambda code: mock_html_js)

    ref = client.post('/api/news/cn-funds/009001/refresh')
    assert ref.status_code == 200, ref.text
    rj = ref.json()
    assert rj['ok'] is True
    assert rj['ingested_items'] == 3  # Intraday A-share topic flash strictly excluded!
    assert set(rj['categories_seen']) == {'dividend', 'purchase_limit', 'periodic_report'}

    # Verify read-only overview (zero network!) shows disclosures + A5 underlying company 600519.SS + 88% undisclosed!
    def forbid_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_outbound)
    ov = client.get('/api/news/cn-funds/overview')
    assert ov.status_code == 200, ov.text
    ov_j = ov.json()
    assert ov_j['auto_fetch_enabled'] is False
    assert '禁止执行返回脚本' in ov_j['boundary_note']
    f_item = next(f for f in ov_j['funds'] if f['fund_code'] == '009001')
    assert len(f_item['disclosures']) == 3
    assert any(u['child_symbol'] == '600519.SS' and Decimal(u['effective_weight']) == Decimal('0.12') for u in f_item['underlying_companies'])
    assert Decimal(f_item['undisclosed_weight']) == Decimal('0.88')

    # Verify failure preserves previous last_success_at and returns CSRC manual URL fallback
    with Session() as s:
        st_before = s.scalar(
            select(ProfileRefreshState).where(
                ProfileRefreshState.profile_id == prof_id,
                ProfileRefreshState.source == 'fundf10_cn',
            )
        )
        assert st_before is not None and st_before.last_success_at is not None
        prev_ok_at = st_before.last_success_at

    monkeypatch.setattr(
        ns,
        'fetch_fundf10_disclosures_raw',
        lambda code: (_ for _ in ()).throw(
            OutboundHttpError(domain='market', kind='timeout', safe_message='timeout', retryable=True)
        ),
    )
    fail_ref = client.post('/api/news/cn-funds/009001/refresh')
    assert fail_ref.status_code == 200
    assert fail_ref.json()['ok'] is False
    assert fail_ref.json()['fallback_manual_url'] == 'https://eid.csrc.gov.cn/fund/disclose/index.html'
    with Session() as s:
        st_after = s.scalar(
            select(ProfileRefreshState).where(
                ProfileRefreshState.profile_id == prof_id,
                ProfileRefreshState.source == 'fundf10_cn',
            )
        )
        assert st_after.status == 'failed'
        assert st_after.last_success_at == prev_ok_at


def test_n4_crypto_context_verified_directory_no_derivative_inheritance_and_vol_percentile(client, monkeypatch):
    """Crypto context keeps VERIFIED_CRYPTO_DIRECTORY for confirmed spot only, blocks derivatives,
    computes realized vol percentile from local cache, and makes zero outbound calls."""
    assert batch(
        client,
        holding(currency='USD', symbol='BTC', value='6000', asset_type='crypto', market='CRYPTO'),
        holding(currency='USD', symbol='BTC-USDT-SWAP', value='1000', asset_type='crypto', market='CRYPTO'),
    ).status_code == 200

    # Seed 30 cached CRYPTO daily bars for BTC
    today = pnl_calendar.bj_today()
    bars = [
        pe.PriceBarRecord(
            market='CRYPTO',
            symbol='BTC',
            trading_date=today - timedelta(days=30 - i),
            business_date_bj=today - timedelta(days=30 - i),
            price_basis='unadjusted_close',
            source='okx',
            close_price=Decimal('90000') + Decimal((i % 5) * 800 + i * 100),
            currency='USD',
        )
        for i in range(30)
    ]
    with Session.begin() as s:
        pe.persist_price_bars(s, bars)

    def forbid_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_outbound)
    r = client.get('/api/news/crypto/context')
    assert r.status_code == 200, r.text
    data = r.json()
    assert data['auto_fetch_enabled'] is False
    assert '不抓取币圈快讯' in data['boundary_note']
    assert '不代表风险消失' in data['boundary_note']
    assert len(data['upcoming_macro_events']) > 0

    by_sym = {h['symbol']: h for h in data['holdings']}
    assert by_sym['BTC']['verified_in_directory'] is True
    assert len(by_sym['BTC']['official_entries']) >= 1
    assert by_sym['BTC']['vol_percentile_250d'] is not None
    assert by_sym['BTC']['vol_sample_days'] == 30

    # Derivative MUST NOT inherit spot project official directory!
    assert by_sym['BTC-USDT-SWAP']['verified_in_directory'] is False
    assert by_sym['BTC-USDT-SWAP']['official_entries'] == []
