"""Regression tests for P0-B: live feeder fund day evaluation, carry_nav->feeder_estimate migration, and subportfolio filtering."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from test_api import client, isolated_uploads  # noqa: F401
from app import fx as fx_mod, live_quote_engine as live_eng, pnl_calendar, portfolio_live, portfolio_subportfolio as subp, position_events
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ

D = Decimal


def _seed_fx(day_open: date, day_close: date, cny_rate: str = '7.00') -> None:
    ts = datetime(day_close.year, day_close.month, day_close.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    with Session.begin() as s:
        for d in (day_open, day_close):
            fixing = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
            fx_mod.save_historical_fx_day(s, d, {
                'date': d.isoformat(), 'fx_as_of_date': d.isoformat(), 'base': 'USD',
                'rates': {'USD': '1', 'USDT': '1', 'CNY': cny_rate, 'MYR': '4.40'},
                'source': 'TestFX', 'as_of': fixing.isoformat(), 'fetched_at': ts.isoformat(),
                'is_estimated': False, 'estimated_currencies': [],
            })


def test_p0b_preopen_flat_tick_carry_nav_migration_and_idempotency(client, monkeypatch):
    """Pre-open `carry_nav` migrates atomically & idempotently to `feeder_estimate` on first valid tick (including 0% change)."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t_preopen = datetime(2026, 12, 17, 9, 0, 0, tzinfo=BJ_TZ)
    clock = [t_preopen.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(date(2026, 12, 16), D('2'))])

    def yahoo(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [(datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), D('1'))], D('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', yahoo)

    r0 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r0['fund_summary']['feeder_estimate_count'] == 0
    assert r0['fund_summary']['awaiting_nav_count'] == 1
    assert D(r0['coverage']['carry_nav_pct']) == D('100.0')
    assert r0['fund_details'][0]['valuation_tier'] == 'carry_nav'

    # Apply sequence of ticks starting with flat 0% change (`price == p_ref == 1`) -> down -> up -> flat
    expected_sequence = ['1', '0.99', '1.01', '1']
    for i, px in enumerate(expected_sequence):
        tick_bj = datetime(2026, 12, 17, 9, 31, i * 4, tzinfo=BJ_TZ)
        clock[0] = tick_bj.astimezone(timezone.utc)
        live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', D(px), tick_bj, source='Yahoo Fast')
        mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
        assert mem_doc is not None

        diff = D('1000') * (D(px) - D('1')) * D('0.95')
        exp_val = D('1000') + diff
        cur_cny = mem_doc['per_currency']['CNY']
        fd = mem_doc['fund_details'][0]

        assert D(cur_cny['tier_values'].get('carry_nav', 0)) == D('0')
        assert D(cur_cny['tier_values']['feeder_estimate']) == exp_val
        assert D(cur_cny['closing_total']) == exp_val
        assert D(cur_cny['closing_total_no_fund_est']) == D('1000')
        assert D(cur_cny['cn_fund_pnl']) == diff

        assert fd['valuation_tier'] == 'feeder_estimate'
        assert fd['valuation_label'] == '联接盘中估算'
        assert fd['proxy_last_time'] == tick_bj.isoformat()
        assert fd['quote_time'] == tick_bj.isoformat()
        assert fd['sampled_at'] == tick_bj.isoformat()
        assert fd['quote_state'] == 'live'
        assert fd['quote_state_label'] == '交易中实时'
        assert fd['quote_lag_sec'] == 0
        assert fd['delay_frozen'] is False
        assert D(fd['market_value']) == exp_val
        assert D(fd['pnl']) == diff
        expected_ret = ((D(px) - D('1')) * D('100')).quantize(D('0.01'))
        assert D(fd['proxy_return_pct']) == expected_ret

        # API read reflects identical migrated fund_summary, status & data_quality
        api_doc = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
        assert api_doc['status'] == 'estimated'
        assert api_doc['fund_summary']['feeder_estimate_count'] == 1
        assert api_doc['fund_summary']['awaiting_nav_count'] == 0
        assert api_doc['fund_summary']['carry_closed_count'] == 0
        assert api_doc['fund_summary']['carry_waiting_count'] == 0
        assert D(api_doc['coverage']['carry_nav_pct']) == D('0')
        assert D(api_doc['coverage']['feeder_estimate_pct']) == D('100.0')
        assert D(api_doc['net_pnl']) == diff
        assert D(api_doc['net_pnl_no_fund_est']) == D('0')
        assert api_doc['data_quality']['latest_quote_at'] == tick_bj.isoformat()
        assert datetime.fromisoformat(api_doc['data_quality']['sampled_at']) == tick_bj


def test_p0b_subscription_fee_and_same_day_buy_sell_via_real_actions(client, monkeypatch):
    """Real PositionActions for subscription (fee=15) + partial priced redemption preserve fixed PnL/fees in baseline & subportfolio."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    # Same-day external buy (amount=100, fee=15 -> qty +50) and priced sell to cash (qty=100, amount=210, fee=2, in-transit)
    r_buy = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'buy_external', 'settlement_status': 'settled',
        'occurred_at': '2026-12-17T09:40:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '50', 'price': '2.00', 'amount': '100', 'fee': '15',
    })
    assert r_buy.status_code == 200, r_buy.text

    r_sell = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T09:50:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '100', 'price': None, 'amount': '210', 'fee': '2',
    })
    assert r_sell.status_code == 200, r_sell.text

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(date(2026, 12, 16), D('2'))])

    def yahoo(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [
            (datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), D('1')),
            (datetime(2026, 12, 17, 9, 59, tzinfo=BJ_TZ), D('1')),
        ], D('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', yahoo)

    live0 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    asset_key = live0['available_assets'][0]['asset_key']
    fixed = (D('210') - D('2') * D('100') - D('2')) - D('15')  # +8 - 15 = -7
    assert D(live0['net_pnl']) == fixed
    assert D(live0['net_pnl_no_fund_est']) == fixed
    assert D(live0['in_transit']['receivable_total']) == D('208')
    assert D(live0['total_assets']) == D('800') + D('100') + D('208')  # 1108

    # Subportfolio: no future 15:00 points, exact fixed PnL & synchronized capital flow (0 FX error)
    sub = client.get('/api/portfolio/live-pnl/subportfolio', params={'asset_keys': asset_key, 'display_currency': 'CNY'}).json()
    assert max(pt['ts'] for pt in sub['points']) <= int(t0.timestamp())
    assert D(sub['net_pnl']) == fixed
    assert D(sub['net_pnl_no_fund_est']) == fixed
    assert all(D(pt['fx']) == D('0') for pt in sub['points'])

    # Live recompute at 10:01 (+1% proxy -> rem 400sh * 2 + 100 buy = 900 -> +7.60 proxy diff)
    tick_bj = datetime(2026, 12, 17, 10, 1, 0, tzinfo=BJ_TZ)
    clock[0] = tick_bj.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', D('1.01'), tick_bj, source='Yahoo Fast')
    mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    assert mem_doc is not None

    diff = D('800') * D('0.01') * D('0.95')  # +7.60
    exp_mv = D('900') + diff                 # 907.60
    cur_cny = mem_doc['per_currency']['CNY']
    assert D(cur_cny['cn_fund_pnl']) == fixed + diff
    assert D(mem_doc['fund_details'][0]['market_value']) == exp_mv
    assert D(cur_cny['tier_values']['feeder_estimate']) == exp_mv
    assert D(cur_cny['closing_total']) == exp_mv + D('208')
    assert D(cur_cny['closing_total_no_fund_est']) == D('1108')  # unchanged by intraday tick, keeps fixed -7!

    api_doc = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
    assert D(api_doc['net_pnl']) == fixed + diff
    assert D(api_doc['net_pnl_no_fund_est']) == fixed


@pytest.mark.parametrize('sell_qty_str,exp_rem_mv_base', [('100', D('800')), ('500', D('0'))])
def test_p0b_unpriced_partial_and_full_redemption_receivable_sync(client, monkeypatch, sell_qty_str, exp_rem_mv_base):
    """Unpriced in-transit redemption (partial and full) separates MV delta from receivable delta while keeping PnL conservation exact."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    r_red = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T09:50:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': sell_qty_str, 'price': None, 'amount': None, 'fee': '2',
    })
    assert r_red.status_code == 200, r_red.text

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(date(2026, 12, 16), D('2'))])

    def yahoo(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [
            (datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), D('1')),
            (datetime(2026, 12, 17, 9, 59, tzinfo=BJ_TZ), D('1')),
        ], D('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', yahoo)
    client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY')

    # Tick moves ETF +1% -> est_nav = 2 * 1.0095 = 2.019
    tick_bj = datetime(2026, 12, 17, 10, 1, 0, tzinfo=BJ_TZ)
    clock[0] = tick_bj.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', D('1.01'), tick_bj, source='Yahoo Fast')
    mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    assert mem_doc is not None

    sell_qty = D(sell_qty_str)
    rem_qty = D('500') - sell_qty
    est_nav = D('2') * (D('1') + D('0.01') * D('0.95'))
    exp_mv = rem_qty * est_nav
    exp_rec = sell_qty * est_nav - D('2')
    exp_pnl = (est_nav - D('2')) * rem_qty + (sell_qty * est_nav - D('2') * sell_qty - D('2'))

    cur_cny = mem_doc['per_currency']['CNY']
    assert D(mem_doc['fund_details'][0]['market_value']) == exp_mv
    assert D(cur_cny['tier_values']['feeder_estimate']) == exp_mv
    assert D(cur_cny['in_transit_receivable']) == exp_rec
    assert D(cur_cny['tier_values']['in_transit']) == exp_rec
    assert D(cur_cny['closing_total']) == exp_mv + exp_rec
    assert D(cur_cny['cn_fund_pnl']) == exp_pnl
    # Baseline no_fund_est holds ref_nav=2: rem MV = rem_qty*2, rec = sell_qty*2 - 2
    assert D(cur_cny['closing_total_no_fund_est']) == exp_rem_mv_base + (sell_qty * D('2') - D('2'))


def test_p0b_subportfolio_filters_out_of_window_points_and_flows(client, monkeypatch):
    """Subportfolio reconstruction strictly clamps/filters stale future points & flows beyond doc_final_ts."""
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t0.astimezone(timezone.utc))
    monkeypatch.setattr(fx_mod, 'now', lambda: t0.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    day_start_ts = int(datetime(2026, 12, 17, 0, 0, tzinfo=BJ_TZ).timestamp())
    doc_final_ts = int(t0.timestamp())
    future_1500_ts = int(datetime(2026, 12, 17, 15, 0, tzinfo=BJ_TZ).timestamp())

    stored_doc = {
        'schema': 1,
        'date': '2026-12-17',
        'latest_seq': 2,
        'curve_version': 1,
        'coverage_sig': 'sig',
        'valued_count': 1,
        'active_markets': ['CN'],
        'fx_open': {'fx_as_of_date': '2026-12-16', 'rates': {'USD': '1', 'CNY': '7.00'}},
        'fx_close': {'fx_as_of_date': '2026-12-17', 'rates': {'USD': '1', 'CNY': '7.00'}},
        'per_currency': {},
        'fund_details': [],
        'unvalued_items': [],
        'pending_verification': [],
        'stale_warnings': [],
        'points': [
            {'seq': 1, 'ts': day_start_ts, 't': '00:00', 'by_currency': {}, 'fx': {'rates': {'USD': '1', 'CNY': '7.00'}, 'as_of_date': '2026-12-16'}},
            {'seq': 2, 'ts': doc_final_ts, 't': '10:00', 'by_currency': {}, 'fx': {'rates': {'USD': '1', 'CNY': '7.00'}, 'as_of_date': '2026-12-17'}},
        ],
        'updated_at': t0.isoformat(),
    }
    sub_doc = {
        'schema': 1,
        'date': '2026-12-17',
        'assets': {
            'manual:007466:CNY': {
                'asset_key': 'manual:007466:CNY',
                'symbol': '007466',
                'currency': 'CNY',
                'market': 'FUND_CN',
                'asset_type': 'fund',
                'category': 'cn_fund',
                'active_market': 'CN',
                'valuation_tier': 'feeder_estimate',
                'valuation_label': '联接盘中估算',
                'is_feeder_est': True,
                'is_unvalued': False,
                'has_intraday_series': True,
                'open_val': '1000',
                'close_val': '1100',
                'close_val_no_fund_est': '1100',
                'pnl': '-15',
                'pnl_no_fund_est': '-15',
                # Deliberately inject future 15:00 point & future 15:00 flow alongside real 10:00 point/flow
                'points': [
                    {'ts': doc_final_ts, 't': '10:00', 'val': '1100', 'pnl': '-15', 'intraday_quote': True},
                    {'ts': future_1500_ts, 't': '15:00', 'val': '1100', 'pnl': '-15', 'intraday_quote': True},
                ],
                'capital_flows': [
                    {'ts': doc_final_ts, 't': '10:00', 'amount': '115'},
                    {'ts': future_1500_ts, 't': '15:00', 'amount': '999'},
                ],
            },
        },
    }

    payload = subp.build_subportfolio_payload(
        stored_doc,
        sub_doc,
        [{'key': 'manual:007466:CNY', 'symbol': '007466', 'currency': 'CNY', 'market': 'FUND_CN', 'asset_type': 'fund'}],
        ['manual:007466:CNY'],
        'CNY',
        target_day=date(2026, 12, 17),
    )
    assert payload is not None
    assert max(pt['ts'] for pt in payload['points']) <= doc_final_ts
    assert min(pt['ts'] for pt in payload['points']) >= day_start_ts
    assert D(payload['net_pnl']) == D('-15')
    assert D(payload['net_pnl_no_fund_est']) == D('-15')
    assert D(payload['net_capital_flow']) == D('115')


@pytest.mark.parametrize('case,expected_fixed', [
    ('buy', D('-15')),
    ('partial', D('8')),
    ('pending', D('-2')),
    ('withdraw', D('8')),
])
def test_p0b_intraday_action_timing_no_backwrite_no_lookahead_and_unpriced_flow_diff(client, monkeypatch, case, expected_fixed):
    """Intraday actions at 10:00 never back-write 09:45, use known 09:45 quote at 10:00 (no lookahead),
    diff cumulative unpriced-redemption capital flows at each point, and match across subportfolio/main/calendar charts."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t_now = datetime(2026, 12, 17, 11, 0, 0, tzinfo=BJ_TZ)
    clock = [t_now.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    action_payload = {
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T10:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '100', 'price': '2.10', 'amount': '210', 'fee': '2',
    }
    if case == 'pending':
        action_payload.pop('price')
        action_payload.pop('amount')
    elif case == 'withdraw':
        action_payload.update({'action_type': 'sell_withdraw', 'settlement_status': 'settled'})
    elif case == 'buy':
        action_payload.update({'action_type': 'buy_external', 'settlement_status': 'settled', 'quantity': '50', 'amount': '100', 'price': '2', 'fee': '15'})

    assert client.post('/api/position-actions', json=action_payload).status_code == 200

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(date(2026, 12, 16), D('2'))])

    def yahoo(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [
            (datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), D('1')),
            (datetime(2026, 12, 17, 9, 45, tzinfo=BJ_TZ), D('1.01')),
            (datetime(2026, 12, 17, 10, 30, tzinfo=BJ_TZ), D('1.02')),
            (datetime(2026, 12, 17, 10, 59, tzinfo=BJ_TZ), D('1')),
        ], D('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', yahoo)

    live = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert D(live['net_pnl']) == expected_fixed
    assert D(live['net_pnl_no_fund_est']) == expected_fixed

    # Expected non-lookahead PnL at 10:00 (evaluated using known 09:45 quote -> est_nav = 2.019) and 10:30 (est_nav = 2.038)
    rem_mult_after = D('1000') if case in {'buy', 'pending'} else D('800')
    pnl_at_1000_expected = {
        'buy': D('500') * D('0.019') - D('15'),                 # +9.5 - 15 = -5.5
        'partial': D('400') * D('0.019') + D('8'),                # +7.6 + 8  = +15.6
        'withdraw': D('400') * D('0.019') + D('8'),               # +15.6
        'pending': D('500') * D('0.019') - D('2'),                # +9.5 - 2  = +7.5 (unpriced sell tracks est_nav!)
    }[case]
    pnl_at_1030_expected = expected_fixed + D('0.019') * rem_mult_after

    # 1. Main live chart points
    main_by_t = {pt['t']: pt for pt in live['points']}
    assert D(main_by_t['00:00']['net_pnl']) == D('0')
    assert D(main_by_t['09:45']['net_pnl']) == D('9.5')
    assert D(main_by_t['09:45']['net_pnl_no_fund_est']) == D('0')
    assert D(main_by_t['10:00']['net_pnl']) == pnl_at_1000_expected
    assert D(main_by_t['10:00']['net_pnl_no_fund_est']) == expected_fixed
    assert D(main_by_t['10:30']['net_pnl']) == pnl_at_1030_expected
    assert D(main_by_t['10:30']['net_pnl_no_fund_est']) == expected_fixed
    assert all(D(pt['fx']) == D('0') for pt in live['points'])

    # 2. Subportfolio chart points
    k = live['available_assets'][0]['asset_key']
    sub = client.get('/api/portfolio/live-pnl/subportfolio', params={'asset_keys': k, 'display_currency': 'CNY'}).json()
    sub_by_t = {pt['t']: pt for pt in sub['points']}
    assert D(sub_by_t['00:00']['net_pnl']) == D('0')
    assert D(sub_by_t['09:45']['net_pnl']) == D('9.5')
    assert D(sub_by_t['09:45']['net_pnl_no_fund_est']) == D('0')
    assert D(sub_by_t['10:00']['net_pnl']) == pnl_at_1000_expected
    assert D(sub_by_t['10:00']['net_pnl_no_fund_est']) == expected_fixed
    assert D(sub_by_t['10:30']['net_pnl']) == pnl_at_1030_expected
    assert D(sub_by_t['10:30']['net_pnl_no_fund_est']) == expected_fixed
    assert all(D(pt['fx']) == D('0') for pt in sub['points'])

    # 3. Calendar day reconciliation preserves daily contract (points=[] on feeder proxy, exact day pnl)
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    assert D(cal_day['net_pnl']) == expected_fixed
    assert cal_day['assets'][0]['points'] == []


def test_p0b_prior_day_post_cutoff_subscription_follows_daily_rule(client, monkeypatch):
    """Prior-day post-15:00 subscription effective today follows daily rule from first intraday bar (00:00 remains 0)."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t_now = datetime(2026, 12, 17, 11, 0, 0, tzinfo=BJ_TZ)
    clock = [t_now.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    # Submitted after 15:00 yesterday -> effective on 2026-12-17 without an intraday 2026-12-17 action timestamp
    assert client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'buy_external', 'settlement_status': 'settled',
        'occurred_at': '2026-12-16T15:30:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '50', 'amount': '100', 'price': '2', 'fee': '15',
    }).status_code == 200

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(date(2026, 12, 16), D('2'))])

    def yahoo(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [
            (datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), D('1')),
            (datetime(2026, 12, 17, 9, 45, tzinfo=BJ_TZ), D('1.01')),
            (datetime(2026, 12, 17, 10, 59, tzinfo=BJ_TZ), D('1')),
        ], D('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', yahoo)

    live = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    k = live['available_assets'][0]['asset_key']
    sub = client.get('/api/portfolio/live-pnl/subportfolio', params={'asset_keys': k, 'display_currency': 'CNY'}).json()
    sub_by_t = {pt['t']: pt for pt in sub['points']}
    assert D(sub_by_t['00:00']['net_pnl']) == D('0')
    assert D(sub_by_t['09:45']['net_pnl']) == D('9.5') - D('15')
    assert D(sub_by_t['10:59']['net_pnl']) == D('-15')
    assert all(D(pt['fx']) == D('0') for pt in sub['points'])

