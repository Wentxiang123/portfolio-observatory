"""Isolated regression tests for PnL Calendar (Beijing Time, FUND_CN NAV, fixed shares, idempotency, CLI job)."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads, upload
from test_domain import deposit, row
from app import calendar_job, pnl_calendar
from app.pnl_calendar import BJ_TZ


def test_us_cross_midnight_and_principal_exclusion():
    # US stock trading across Beijing midnight:
    # 2026-12-14 23:55 BJ: 100
    # 2026-12-15 00:05 BJ: 110 (start qty=10 -> +100)
    # 2026-12-15 01:00 BJ: intraday BUY +10 shares (principal change, NOT profit)
    # 2026-12-15 02:00 BJ: 115 (qty=20 -> +5*20 = +100 -> total +200, NOT 300)
    bars = [
        (datetime(2026, 12, 14, 22, 0, tzinfo=BJ_TZ), Decimal('98')),
        (datetime(2026, 12, 14, 23, 55, tzinfo=BJ_TZ), Decimal('100')),
        (datetime(2026, 12, 15, 0, 5, tzinfo=BJ_TZ), Decimal('110')),
        (datetime(2026, 12, 15, 2, 0, tzinfo=BJ_TZ), Decimal('115')),
    ]
    ref, day_bars = pnl_calendar._slice_day_bars(bars, date(2026, 12, 15))
    assert ref == Decimal('100')
    assert len(day_bars) == 2

    intraday_deltas = [(datetime(2026, 12, 15, 1, 0, tzinfo=BJ_TZ), Decimal('10'))]
    pnl, end_price, pts = pnl_calendar._compute_asset_intraday_pnl(
        ref, day_bars, Decimal('10'), intraday_deltas
    )
    assert end_price == Decimal('115')
    assert pnl == Decimal('200')
    assert [p['t'] for p in pts] == ['00:05', '02:00']
    assert [Decimal(p['pnl']) for p in pts] == [Decimal('100'), Decimal('200')]


def test_fixed_snapshot_shares_etf_no_drift_and_fund_cn_nav_backfill(client, monkeypatch):
    # Freeze "today" in Beijing Time to 2026-12-16 (Wednesday)
    fixed_now = datetime(2026, 12, 16, 14, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)

    # 1. Create manual ETF (QQQM, USD, NO entered quantity) valued at 1000 on 2026-12-14 15:00 BJ
    #    and manual FUND_CN (000001, CNY, NO entered quantity) valued at 2000 on 2026-12-14 15:00 BJ
    resp = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None,
                'currency': 'USD',
                'symbol': 'QQQM',
                'value': '1000',
                'asset_type': 'etf',
                'market': 'US',
                'market_symbol': 'QQQM',
                'as_of': '2026-12-14T15:00:00+08:00',
            },
            {
                'account_id': None,
                'currency': 'CNY',
                'symbol': '000001',
                'value': '2000',
                'asset_type': 'fund',
                'market': 'FUND_CN',
                'market_symbol': '000001',
                'as_of': '2026-12-14T15:00:00+08:00',
            },
        ],
    })
    assert resp.status_code == 200, resp.text

    # Mock Yahoo 5m bars for QQQM:
    # At snapshot 2026-12-14 15:00 BJ -> last bar <= 15:00 is 100.00 -> fixed shares = 1000 / 100 = 10
    # On 2026-12-15 -> rises from 100 to 120 (+20 * 10 = +200)
    # On 2026-12-16 -> rises from 120 to 150 (+30 * 10 = +300; shares MUST remain 10, NOT 1000/150!)
    qqqm_bars = [
        (datetime(2026, 12, 14, 4, 0, tzinfo=BJ_TZ), Decimal('100')),
        (datetime(2026, 12, 15, 22, 30, tzinfo=BJ_TZ), Decimal('110')),
        (datetime(2026, 12, 15, 23, 55, tzinfo=BJ_TZ), Decimal('120')),
        (datetime(2026, 12, 16, 2, 0, tzinfo=BJ_TZ), Decimal('150')),
    ]
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_yahoo_intraday',
        lambda sym, range_str='10d': (qqqm_bars, Decimal('100')),
    )

    # Mock Eastmoney FUND_CN NAV:
    # Initially 2026-12-15 NAV is NOT yet published (only 12-13 and 12-14 exist)
    fund_state = {
        'navs': [
            (date(2026, 12, 13), Decimal('1.90')),
            (date(2026, 12, 14), Decimal('2.00')),  # snapshot_value 2000 / 2.00 = 1000 fixed shares
        ]
    }
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_eastmoney_fund_nav_history',
        lambda code: list(fund_state['navs']),
    )

    # Run refresh for 3 days (12-14, 12-15, 12-16)
    r1 = client.post('/api/calendar/refresh', json={'days': 3})
    assert r1.status_code == 200

    # Verify QQQM fixed shares = 10 on BOTH 12-15 and 12-16 (no share drift!)
    d15_usd = client.get('/api/calendar/day?date=2026-12-15&currency=USD').json()
    assert d15_usd['status'] == 'final'
    assert d15_usd['is_estimated'] is True
    assert Decimal(d15_usd['pnl']) == Decimal('200')
    assert Decimal(d15_usd['assets'][0]['quantity']) == Decimal('10')
    assert 'snapshot_implied_shares' in d15_usd['assets'][0]['quantity_basis']

    d16_usd = client.get('/api/calendar/day?date=2026-12-16&currency=USD').json()
    assert d16_usd['status'] == 'provisional'
    assert Decimal(d16_usd['pnl']) == Decimal('300')
    assert Decimal(d16_usd['assets'][0]['quantity']) == Decimal('10')

    # Verify FUND_CN on 12-15 is initially 'missing' (NAV not yet published, no fake intraday curve)
    d15_cny = client.get('/api/calendar/day?date=2026-12-15&currency=CNY').json()
    assert d15_cny['status'] == 'missing'
    assert d15_cny['pnl'] is None
    assert d15_cny['assets'][0]['points'] == []
    assert '尚未公布' in (d15_cny['assets'][0]['error'] or '')

    # Now Eastmoney publishes 2026-12-15 NAV = 2.05 -> fixed shares 1000 * (2.05 - 2.00) = +50
    fund_state['navs'].append((date(2026, 12, 15), Decimal('2.05')))
    # Simulate Yahoo failing on second run: already-finalized 2026-12-15 USD MUST NOT be overwritten!
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_yahoo_intraday',
        lambda sym, range_str='10d': (_ for _ in ()).throw(RuntimeError('yahoo timeout')),
    )

    # Run standalone calendar_job (idempotent + gap backfill)
    job_res = calendar_job.run_calendar_job(days=3, owner='legacy')
    assert 'legacy' in job_res['owners']

    # 2026-12-15 CNY is now backfilled to final +50 with NO fabricated intraday points
    d15_cny_after = client.get('/api/calendar/day?date=2026-12-15&currency=CNY').json()
    assert d15_cny_after['status'] == 'final'
    assert Decimal(d15_cny_after['pnl']) == Decimal('50')
    assert d15_cny_after['assets'][0]['points'] == []
    assert Decimal(d15_cny_after['assets'][0]['quantity']) == Decimal('1000')

    # 2026-12-15 USD stayed intact (+200, final) despite Yahoo failure!
    d15_usd_after = client.get('/api/calendar/day?date=2026-12-15&currency=USD').json()
    assert d15_usd_after['status'] == 'final'
    assert Decimal(d15_usd_after['pnl']) == Decimal('200')

    # Future date returns blank 'future' and refresh rejects future date with 422
    fut = client.get('/api/calendar/day?date=2026-12-17&currency=USD').json()
    assert fut['status'] == 'future'
    assert fut['pnl'] is None
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17'}).status_code == 422

    # Month endpoint summarizes USD month total (+200 + 300 = +500)
    m_usd = client.get('/api/calendar/month?month=2026-12&currency=USD').json()
    assert m_usd['currency'] == 'USD'
    assert 'CNY' in m_usd['available_currencies']
    assert Decimal(m_usd['month_total_pnl']) == Decimal('500')
