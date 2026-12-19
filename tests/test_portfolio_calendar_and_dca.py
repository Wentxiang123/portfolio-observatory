"""Isolated acceptance tests for All-Portfolio Multi-Currency PnL Calendar, Position Actions, and DCA Plans."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app import fx as fx_mod, pnl_calendar, position_events
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ, day_setting_key


def test_section2_reconciliation_example_cny_usd_and_unheld_myr(client, monkeypatch):
    """Exact verification of the reconciliation example in 收益日历修改方案_多币种全组合.md Section 2."""
    fixed_now = datetime(2026, 12, 17, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)

    day_str = '2026-12-16'
    prev_day = date(2026, 12, 15)
    target_day = date(2026, 12, 16)

    # Store exact opening (12-15) and closing (12-16) historical FX rates:
    # USD/CNY 7.00 -> 7.10, USD/MYR 4.40 -> 4.45, USDT = 1 USD
    with Session.begin() as s:
        fx_mod.save_historical_fx_day(s, prev_day, {
            'date': '2026-12-15',
            'fx_as_of_date': '2026-12-15',
            'base': 'USD',
            'rates': {'USD': '1', 'CNY': '7.00', 'USDT': '1', 'MYR': '4.40'},
            'source': 'TestFX',
            'as_of': '2026-12-15T00:00:00+00:00',
            'fetched_at': fixed_now.isoformat(),
            'is_estimated': False,
            'estimated_currencies': [],
        })
        fx_mod.save_historical_fx_day(s, target_day, {
            'date': '2026-12-16',
            'fx_as_of_date': '2026-12-16',
            'base': 'USD',
            'rates': {'USD': '1', 'CNY': '7.10', 'USDT': '1', 'MYR': '4.45'},
            'source': 'TestFX',
            'as_of': '2026-12-16T00:00:00+00:00',
            'fetched_at': fixed_now.isoformat(),
            'is_estimated': False,
            'estimated_currencies': [],
        })
        # Seed exact schema-3 per-currency day snapshots for legacy owner:
        # CNY: 700 cash open, +100 deposit -> 800 cash close, 0 market PnL
        s.merge(Setting(key=day_setting_key('legacy', 'CNY', day_str), value={
            'schema': 3, 'date': day_str, 'currency': 'CNY', 'timezone': 'Asia/Shanghai',
            'status': 'final', 'is_provisional': False, 'is_estimated': False,
            'pnl': '0', 'opening_market_value': '0', 'closing_market_value': '0',
            'cash_open': '700', 'cash_close': '800', 'opening_total': '700', 'closing_total': '800',
            'net_flow': '100',
            'external_flows': [{'occurred_at': '2026-12-16T14:00:00+08:00', 't': '14:00', 'currency': 'CNY', 'amount': '100', 'kind': 'deposit', 'note': '入金'}],
            'covered_count': 0, 'closed_count': 0, 'missing_count': 0, 'total_count': 0,
            'timeline': [], 'assets': [], 'notes': [], 'updated_at': fixed_now.isoformat(),
        }))
        # USD: 100 USD stock -> 102 USD (+2 USD)
        s.merge(Setting(key=day_setting_key('legacy', 'USD', day_str), value={
            'schema': 3, 'date': day_str, 'currency': 'USD', 'timezone': 'Asia/Shanghai',
            'status': 'final', 'is_provisional': False, 'is_estimated': False,
            'pnl': '2', 'opening_market_value': '100', 'closing_market_value': '102',
            'cash_open': '0', 'cash_close': '0', 'opening_total': '100', 'closing_total': '102',
            'net_flow': '0', 'external_flows': [],
            'covered_count': 1, 'closed_count': 0, 'missing_count': 0, 'total_count': 1,
            'timeline': [{'t': '22:00', 'pnl': '2'}],
            'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AAPL', 'quantity': '1', 'quantity_basis': 'manual_snapshot', 'is_estimated': False, 'ref_price': '100', 'end_price': '102', 'pnl': '2', 'status': 'ok', 'source': 'Yahoo', 'error': None, 'points': []}],
            'notes': [], 'updated_at': fixed_now.isoformat(),
        }))
        # USDT: 50 USDT crypto -> 50 USDT (0 orig PnL)
        s.merge(Setting(key=day_setting_key('legacy', 'USDT', day_str), value={
            'schema': 3, 'date': day_str, 'currency': 'USDT', 'timezone': 'Asia/Shanghai',
            'status': 'final', 'is_provisional': False, 'is_estimated': False,
            'pnl': '0', 'opening_market_value': '50', 'closing_market_value': '50',
            'cash_open': '0', 'cash_close': '0', 'opening_total': '50', 'closing_total': '50',
            'net_flow': '0', 'external_flows': [],
            'covered_count': 1, 'closed_count': 0, 'missing_count': 0, 'total_count': 1,
            'timeline': [{'t': '22:00', 'pnl': '0'}],
            'assets': [{'asset_key': 'crypto:CRYPTO:USDT:SOL', 'symbol': 'SOL', 'asset_type': 'crypto', 'market': 'CRYPTO', 'market_symbol': 'SOL-USDT', 'quantity': '1', 'quantity_basis': 'manual_snapshot', 'is_estimated': False, 'ref_price': '50', 'end_price': '50', 'pnl': '0', 'status': 'ok', 'source': 'OKX', 'error': None, 'points': []}],
            'notes': [], 'updated_at': fixed_now.isoformat(),
        }))

    # 1. CNY valuation: opening=1750, closing=1879.20, asset_change=+129.20, net_flow=+100, net_pnl=+29.20, price=+14.20, fx=+15.00
    cny_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-16&display_currency=CNY').json()
    assert Decimal(cny_day['opening_total']) == Decimal('1750')
    assert Decimal(cny_day['closing_total']) == Decimal('1879.2')
    assert Decimal(cny_day['asset_change']) == Decimal('129.2')
    assert Decimal(cny_day['net_flow']) == Decimal('100')
    assert Decimal(cny_day['net_pnl']) == Decimal('29.2')
    assert Decimal(cny_day['price_pnl']) == Decimal('14.2')
    assert Decimal(cny_day['fx_pnl']) == Decimal('15')
    assert Decimal(cny_day['opening_total']) + Decimal(cny_day['net_flow']) + Decimal(cny_day['net_pnl']) == Decimal(cny_day['closing_total'])

    # 2. USD valuation: opening=250.00, closing≈264.68, asset_change≈+14.68, net_flow≈+14.08, net_pnl≈+0.59
    usd_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-16&display_currency=USD').json()
    assert abs(Decimal(usd_day['opening_total']) - Decimal('250')) < Decimal('0.01')
    assert abs(Decimal(usd_day['closing_total']) - Decimal('264.676056')) < Decimal('0.01')
    assert abs(Decimal(usd_day['asset_change']) - Decimal('14.676056')) < Decimal('0.01')
    assert abs(Decimal(usd_day['net_flow']) - Decimal('14.084507')) < Decimal('0.01')
    assert abs(Decimal(usd_day['net_pnl']) - Decimal('0.591549')) < Decimal('0.01')

    # 3. Unheld currency MYR works seamlessly on both day and month endpoints
    myr_month = client.get('/api/calendar/month?scope=portfolio&month=2026-12&display_currency=MYR').json()
    assert myr_month['display_currency'] == 'MYR'
    assert myr_month['complete_days'] == 1
    assert Decimal(myr_month['month_net_pnl']) > 0


def test_position_actions_cash_linkage_fund_cutoff_and_revert(client):
    # Seed initial manual holding (AAPL: 10 shares @ 200, cost 2000) and 5000 USD cash
    r_init = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'USD', 'symbol': 'AAPL',
            'value': '2000', 'cost': '2000', 'quantity': '10',
            'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AAPL',
            'as_of': '2026-12-15T10:00:00+08:00',
        }],
    })
    assert r_init.status_code == 200
    assert client.put('/api/portfolio/cash', json={'currency': 'USD', 'amount': '5000', 'expected': None}).status_code == 200

    # 1. buy_cash: buy 5 shares @ 210 (amount=1050, fee=2 -> cash drops by 1052 to 3948, external_flow=0)
    r1 = client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AAPL', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AAPL',
        'action_type': 'buy_cash', 'occurred_at': '2026-12-16T22:30:00+08:00',
        'quantity': '5', 'price': '210', 'fee': '2', 'note': '账内现金加仓',
    })
    assert r1.status_code == 200, r1.text
    a1 = r1.json()['action']
    assert Decimal(a1['external_flow']) == Decimal('0')
    assert Decimal(a1['cash_delta']) == Decimal('-1052')
    assert Decimal(a1['new_state']['quantity']) == Decimal('15')
    assert Decimal(a1['new_state']['cash']) == Decimal('3948')

    # 2. sell_withdraw: sell 5 shares @ 220 (amount=1100, fee=0 -> external_flow=-1100, cash stays 3948)
    r2 = client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AAPL', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AAPL',
        'action_type': 'sell_withdraw', 'occurred_at': '2026-12-16T23:00:00+08:00',
        'quantity': '5', 'price': '220', 'fee': '0',
    })
    assert r2.status_code == 200
    a2 = r2.json()['action']
    assert Decimal(a2['external_flow']) == Decimal('-1100')
    assert Decimal(a2['new_state']['quantity']) == Decimal('10')

    # 3. Revert a1 restores cash and marks reverted=True
    r_rev = client.post(f'/api/position-actions/{a1["id"]}/revert')
    assert r_rev.status_code == 200
    assert r_rev.json()['action']['reverted'] is True

    # 4. FUND_CN 15:00 Beijing Time cutoff test (Wednesday 2026-12-16 14:30 -> 12-16; 15:05 -> 12-17)
    d_before = position_events.compute_fund_cn_nav_date(datetime(2026, 12, 16, 14, 30, tzinfo=BJ_TZ))
    d_after = position_events.compute_fund_cn_nav_date(datetime(2026, 12, 16, 15, 5, tzinfo=BJ_TZ))
    assert d_before == date(2026, 12, 16)
    assert d_after == date(2026, 12, 17)


def test_dca_holiday_deferral_offline_catchup_and_fund_nav_confirm(client, monkeypatch):
    # Freeze today to Wednesday 2026-12-16
    fixed_now = datetime(2026, 12, 16, 21, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(position_events, 'now', lambda: fixed_now)

    # Create weekly FUND_CN DCA scheduled on Saturday (day_of_week=5) starting 2026-12-12
    # Saturday 12-12 must defer to Monday 2026-12-14!
    r_plan = client.post('/api/dca/plans', json={
        'asset_key': 'fund:FUND_CN:CNY:000001',
        'symbol': '000001',
        'display_name': '华夏成长',
        'currency': 'CNY',
        'asset_type': 'fund',
        'market': 'FUND_CN',
        'market_symbol': '000001',
        'amount': '1000',
        'frequency': 'weekly',
        'day_of_week': 5,
        'funding_source': 'external',
        'holiday_policy': 'next_trading_day',
        'fee_rate': '0',
        'start_date': '2026-12-12',
    })
    assert r_plan.status_code == 200, r_plan.text

    listed = client.get('/api/dca/plans').json()
    assert len(listed['plans']) == 1
    assert listed['pending_count'] == 1
    ex = listed['executions'][0]
    assert ex['scheduled_date'] == '2026-12-12'
    assert ex['effective_date'] == '2026-12-14'
    assert ex['status'] == 'awaiting_nav'

    # Mock Eastmoney NAV disclosure for 2026-12-14 = 2.00 -> scan fills estimated_price=2, estimated_quantity=500
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 14), Decimal('2.00'))],
    )
    scan_res = client.post('/api/dca/scan').json()
    assert scan_res['updated'] == 1

    # Idempotent re-scan creates 0 duplicates
    scan_res2 = client.post('/api/dca/scan').json()
    assert scan_res2['created'] == 0

    # Batch confirm confirms the ready execution and creates external_flow=+1000 action
    batch_res = client.post('/api/dca/executions/confirm-batch').json()
    assert batch_res['confirmed'] == 1

    actions = client.get('/api/position-actions?currency=CNY').json()['items']
    assert len(actions) == 1
    assert actions[0]['action_type'] == 'buy_external'
    assert Decimal(actions[0]['external_flow']) == Decimal('1000')
    assert Decimal(actions[0]['quantity']) == Decimal('500')


def test_fund_proxy_close_estimate_and_auto_upgrade_to_official_nav(client, monkeypatch):
    from app import calendar_job, calendar_scheduler

    # Evening 15-min slot check
    assert calendar_scheduler.evening_nav_slot(datetime(2026, 12, 17, 19, 47, tzinfo=BJ_TZ)) == datetime(2026, 12, 17, 19, 45, tzinfo=BJ_TZ)
    assert calendar_scheduler.evening_nav_slot(datetime(2026, 12, 17, 15, 30, tzinfo=BJ_TZ)) is None

    fixed_now = datetime(2026, 12, 17, 15, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)

    # Create manual holding for 007466 (default proxy: 512890.SS @ 0.95)
    r_add = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    })
    assert r_add.status_code == 200

    # 1. Official NAV only up to 12-16 (2.00); proxy ETF 512890.SS rose +2.00% on 12-17 (1.00 -> 1.02)
    nav_state = {'navs': [(date(2026, 12, 16), Decimal('2.00'))]}
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: list(nav_state['navs']))
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_yahoo_intraday',
        lambda sym, range_str='5d': (
            [
                (datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2026, 12, 17, 15, 0, tzinfo=BJ_TZ), Decimal('1.02')),
            ],
            Decimal('1.00'),
        ),
    )

    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17'}).status_code == 200
    d17 = client.get('/api/calendar/day?date=2026-12-17&currency=CNY').json()
    assert d17['status'] == 'provisional'
    assert d17['has_proxy_estimate'] is True
    a0 = d17['assets'][0]
    assert a0['is_proxy_estimate'] is True
    assert a0['proxy_symbol'] == '512890.SS'
    assert a0['points'] == []
    # est_nav = 2.00 * (1 + 0.02 * 0.95) = 2.0380 -> pnl = 0.0380 * 500 = +19.0
    assert Decimal(a0['end_price']) == Decimal('2.038')
    assert Decimal(a0['pnl']) == Decimal('19')

    # 2. Evening: official NAV 2.0400 is published -> next calendar_job auto-upgrades without force=True!
    nav_state['navs'].append((date(2026, 12, 17), Decimal('2.0400')))
    later_now = datetime(2026, 12, 18, 8, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: later_now)
    calendar_job.run_calendar_job(owner='legacy', days=2)

    d17_official = client.get('/api/calendar/day?date=2026-12-17&currency=CNY').json()
    assert d17_official['status'] == 'final'
    assert d17_official['has_proxy_estimate'] is False
    assert Decimal(d17_official['assets'][0]['end_price']) == Decimal('2.04')
    assert Decimal(d17_official['assets'][0]['pnl']) == Decimal('20')

    # 3. User can override proxy via PUT /api/fund-proxies/007466
    r_put = client.put('/api/fund-proxies/007466', json={'proxy_symbol': '515100.SS', 'ratio': '0.92', 'enabled': True})
    assert r_put.status_code == 200
    proxies = client.get('/api/fund-proxies').json()['items']
    assert proxies['007466']['proxy_symbol'] == '515100.SS'
    assert proxies['007466']['source'] == 'user'
