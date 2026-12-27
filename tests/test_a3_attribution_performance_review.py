"""A3 attribution, display-currency FX split, TWR, MWR/XIRR, drawdown, benchmark & weekly/monthly review tests."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, fx, main, pnl_calendar
from app.analytics import performance as perf_mod, price_evidence as pe
from app.analytics.tools import invoke_local_tool


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def _write_days(
    owner: str,
    currency: str,
    rows: list[dict],
    *,
    ledger_version: int = 1,
) -> None:
    with db.Session.begin() as s:
        lv = s.get(db.Setting, f'ledger:{owner}')
        if lv:
            lv.value = {'n': ledger_version}
        else:
            s.add(db.Setting(key=f'ledger:{owner}', value={'n': ledger_version}))
        for r in rows:
            d_iso = r['date']
            doc = {
                'schema': 3,
                'granularity': 'daily_close',
                'currency': currency,
                'date': d_iso,
                'timezone': 'Asia/Shanghai',
                'status': r.get('status', 'final'),
                'calculation_version': 2,
                'ledger_version': ledger_version,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': str(r['open']),
                'closing_total': str(r['close']),
                'net_flow': str(r.get('flow', '0')),
                'net_pnl': str(r['net_pnl']),
                'pnl': str(r.get('price_pnl', r['net_pnl'])),
                'unattributed_pnl': str(r.get('unattr', '0')),
                'ledger_components': {
                    'trade_fees': str(r.get('trade_fees', '0')),
                    'dividends': str(r.get('dividends', '0')),
                    'standalone_fees': str(r.get('standalone_fees', '0')),
                    'withholding_tax': str(r.get('withholding_tax', '0')),
                    'opening_cash': '0',
                },
                'assets': r.get('assets', []),
            }
            k = pnl_calendar.day_setting_key(owner, currency, d_iso)
            existing = s.get(db.Setting, k)
            if existing:
                existing.value = doc
            else:
                s.add(db.Setting(key=k, value=doc))


def test_a3_pure_deposit_pure_dividend_same_day_and_full_redemption(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. Pure deposit with zero return (纯入金无收益)
    _write_days(owner, 'USD', [
        {'date': '2026-08-01', 'open': '0', 'close': '1000', 'flow': '1000', 'net_pnl': '0'},
        {'date': '2026-08-02', 'open': '1000', 'close': '1000', 'flow': '0', 'net_pnl': '0'},
        {'date': '2026-08-03', 'open': '1000', 'close': '1000', 'flow': '0', 'net_pnl': '0'},
    ])
    p1 = client.get('/api/analytics/performance', params={'from': '2026-08-01', 'to': '2026-08-03', 'currency': 'USD'}).json()
    assert p1['status'] == 'complete'
    assert Decimal(p1['data']['twr']) == Decimal('0')
    assert Decimal(p1['data']['xirr_annualized']) == Decimal('0')
    assert Decimal(p1['data']['mwr_period_return']) == Decimal('0')
    assert p1['data']['drawdown']['max_drawdown'] == '0'

    # 2. Pure dividend (纯分红) + deterministic ranking & weekly review
    _write_days(owner, 'USD', [
        {'date': '2026-09-01', 'open': '1000', 'close': '1000', 'net_pnl': '0', 'price_pnl': '0',
         'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'market': 'US', 'pnl': '0'}]},
        {'date': '2026-09-02', 'open': '1000', 'close': '1010', 'net_pnl': '10', 'price_pnl': '0', 'dividends': '10',
         'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'market': 'US', 'pnl': '0'}]},
    ])
    rev = client.get('/api/analytics/review', params={
        'from': '2026-09-01', 'to': '2026-09-02', 'currency': 'USD', 'granularity': 'week',
    }).json()
    assert rev['status'] == 'complete'
    assert Decimal(rev['data']['attribution']['dividends']) == Decimal('10')
    assert Decimal(rev['data']['attribution']['price_pnl']) == Decimal('0')
    assert Decimal(rev['data']['attribution']['cash_contribution']) == Decimal('10')
    assert rev['data']['attribution']['ranking_reliable'] is True
    assert Decimal(rev['data']['performance']['twr']) == Decimal('0.01')
    assert rev['data']['conclusions']
    assert all(c['metric'] and c['evidence_ids'] for c in rev['data']['conclusions'])

    # Single-day review MUST be rejected with 422 (weekly or longer only!)
    assert client.get('/api/analytics/review', params={
        'from': '2026-09-01', 'to': '2026-09-01', 'currency': 'USD', 'granularity': 'week',
    }).status_code == 422

    # 3. Same-day in-and-out with zero capital at risk (同日进出)
    _write_days(owner, 'USD', [
        {'date': '2026-09-10', 'open': '0', 'close': '0', 'flow': '0', 'net_pnl': '0'},
        {'date': '2026-09-11', 'open': '0', 'close': '0', 'flow': '0', 'net_pnl': '0'},
    ])
    p3 = client.get('/api/analytics/performance', params={'from': '2026-09-10', 'to': '2026-09-11', 'currency': 'USD'}).json()
    assert p3['data']['twr'] is None and p3['data']['twr_reason_code'] == 'no_capital_at_risk'
    assert p3['data']['xirr_annualized'] is None and p3['data']['mwr_reason_code'] == 'no_capital_at_risk'

    # 4. Full redemption (全额赎回) -> TWR and MWR both remain valid!
    _write_days(owner, 'USD', [
        {'date': '2026-09-20', 'open': '1000', 'close': '1050', 'flow': '0', 'net_pnl': '50'},
        {'date': '2026-09-21', 'open': '1050', 'close': '0', 'flow': '-1050', 'net_pnl': '0'},
        {'date': '2026-09-22', 'open': '0', 'close': '0', 'flow': '0', 'net_pnl': '0'},
    ])
    p4 = client.get('/api/analytics/performance', params={'from': '2026-09-20', 'to': '2026-09-22', 'currency': 'USD'}).json()
    assert Decimal(p4['data']['twr']) == Decimal('0.05')
    assert p4['data']['xirr_annualized'] is not None and Decimal(p4['data']['xirr_annualized']) > 0


def test_a3_pure_fx_and_multi_flow_per_day_conversion(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. Pure FX change (纯汇变): USD flat 1000, USD->CNY moves 7.00 -> 7.20 => fx_pnl = +200 CNY, price_pnl = 0!
    with db.Session.begin() as s:
        for d, rate in [
            (date(2026, 7, 31), '7.00'),
            (date(2026, 8, 1), '7.10'),
            (date(2026, 8, 2), '7.20'),
        ]:
            fx.save_historical_fx_day(s, d, {
                'date': d.isoformat(), 'fx_as_of_date': d.isoformat(),
                'as_of': f'{d.isoformat()}T00:00:00+00:00',
                'base': 'USD', 'rates': {'USD': '1', 'CNY': rate}, 'source': 'synthetic',
            })
    _write_days(owner, 'USD', [
        {'date': '2026-08-01', 'open': '1000', 'close': '1000', 'flow': '0', 'net_pnl': '0'},
        {'date': '2026-08-02', 'open': '1000', 'close': '1000', 'flow': '0', 'net_pnl': '0'},
    ])
    a1 = client.get('/api/analytics/attribution', params={
        'from': '2026-08-01', 'to': '2026-08-02', 'currency': 'USD', 'display_currency': 'CNY',
    }).json()
    dc = a1['data']['display_conversion']
    assert dc['available'] is True
    assert Decimal(dc['opening']) == Decimal('7000')
    assert Decimal(dc['closing']) == Decimal('7200')
    assert Decimal(dc['price_pnl']) == Decimal('0')
    assert Decimal(dc['fx_pnl']) == Decimal('200')
    assert Decimal(dc['net_pnl']) == Decimal('200')

    # 2. Opposite-sign external flows on different days converted at their own dates (NEVER cancelled at 1 rate!)
    with db.Session.begin() as s:
        for d, rate in [
            (date(2026, 8, 9), '7.00'),
            (date(2026, 8, 10), '7.00'),
            (date(2026, 8, 11), '7.30'),
        ]:
            fx.save_historical_fx_day(s, d, {
                'date': d.isoformat(), 'fx_as_of_date': d.isoformat(),
                'as_of': f'{d.isoformat()}T00:00:00+00:00',
                'base': 'USD', 'rates': {'USD': '1', 'CNY': rate}, 'source': 'synthetic',
            })
    _write_days(owner, 'USD', [
        {'date': '2026-08-10', 'open': '1000', 'close': '2000', 'flow': '1000', 'net_pnl': '0'},
        {'date': '2026-08-11', 'open': '2000', 'close': '1000', 'flow': '-1000', 'net_pnl': '0'},
    ])
    a2 = client.get('/api/analytics/attribution', params={
        'from': '2026-08-10', 'to': '2026-08-11', 'currency': 'USD', 'display_currency': 'CNY',
    }).json()
    assert Decimal(a2['data']['net_flow']) == Decimal('0')
    dc2 = a2['data']['display_conversion']
    assert dc2['available'] is True
    # +1000*7.00 - 1000*7.30 = -300 CNY (exact per-day flow conversion!)
    assert Decimal(dc2['net_flow']) == Decimal('-300')
    assert Decimal(dc2['reconcile_diff']) == Decimal('0')


def test_a3_unrecovered_drawdown_xirr_edge_benchmark_risk_and_ranking_guard(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. XIRR unsolvable (no sign change) & multi-root Descartes risk
    r_nosign, err_nosign = perf_mod.solve_xirr([
        (date(2026, 1, 1), Decimal('-1000')),
        (date(2026, 1, 15), Decimal('-500')),
    ])
    assert r_nosign is None and err_nosign == 'xirr_no_sign_change'

    # Classic polynomial with 2 positive/real roots: -100 at t=0, +230 at t=1yr, -132 at t=2yr -> roots r=0.10 and r=0.20!
    r_multi, err_multi = perf_mod.solve_xirr([
        (date(2025, 1, 1), Decimal('-100')),
        (date(2026, 1, 1), Decimal('230')),
        (date(2027, 1, 1), Decimal('-132')),
    ])
    assert r_multi is None and err_multi == 'xirr_multiple_roots_risk'

    # 2. 25-day curve with unrecovered drawdown (-10%) + cached SP500 benchmark + sample-gated risk metrics!
    start = date(2026, 5, 1)
    # Build 25 days: climb 1000 -> 1100 (day 5), drop to 990 (day 10, -10% DD), recover partially to 1050 (day 25 < 1100 -> 未恢复!)
    vals = [
        1020, 1040, 1060, 1080, 1100,  # peak 1100 on day 5
        1070, 1050, 1030, 1010, 990,   # trough 990 on day 10 (-10%)
        995, 1000, 1005, 1010, 1015,
        1020, 1025, 1030, 1035, 1040,
        1042, 1044, 1046, 1048, 1050,
    ]
    day_rows = []
    prev_v = Decimal('1000')
    for idx, v_int in enumerate(vals):
        cur_v = Decimal(str(v_int))
        d = start + timedelta(days=idx)
        day_rows.append({
            'date': d.isoformat(),
            'open': str(prev_v),
            'close': str(cur_v),
            'net_pnl': str(cur_v - prev_v),
            'price_pnl': str(cur_v - prev_v),
            'assets': [{'asset_key': 'stock:US:USD:SPY', 'symbol': 'SPY', 'market': 'US', 'pnl': str(cur_v - prev_v)}],
        })
        prev_v = cur_v
    _write_days(owner, 'USD', day_rows)

    # Seed 25 days of SP500 benchmark closes in historical_price_bars
    with db.Session.begin() as s:
        bars = []
        for idx in range(-1, 25):
            d = start + timedelta(days=idx)
            px = Decimal('5000') + Decimal(idx * 5)
            bars.append(
                pe.PriceBarRecord(
                    market='US', symbol='^GSPC', trading_date=d, business_date_bj=d,
                    price_basis='unadjusted_close', source='synthetic', close_price=px, currency='USD',
                )
            )
        pe.persist_price_bars(s, bars)

    # Verify strict read-only SQL on performance & review endpoints + tool parity!
    def sql_ro(conn, cursor, statement, parameters, context, many):
        assert statement.strip().split()[0].upper() in {'SELECT', 'SHOW', 'SET', 'BEGIN'}

    event.listen(db.engine, 'before_cursor_execute', sql_ro)
    try:
        params = {'from': '2026-05-01', 'to': '2026-05-25', 'currency': 'USD', 'benchmark': 'SP500'}
        perf = client.get('/api/analytics/performance', params=params).json()
        assert perf['status'] == 'complete'
        dd = perf['data']['drawdown']
        assert dd['available'] is True
        assert Decimal(dd['max_drawdown']) == Decimal('-0.1')
        assert dd['peak_date'] == '2026-05-05' and dd['trough_date'] == '2026-05-10'
        assert dd['recovered'] is False and dd['recovery_label'] == '截至期末未恢复'

        rm = perf['data']['risk_metrics']
        assert rm['available'] is True and rm['sample_size'] == 25
        assert rm['annualized_volatility'] is not None and rm['sharpe_ratio'] is not None
        assert rm['beta'] is not None and rm['correlation'] is not None

        bm = perf['data']['benchmark']
        assert bm['available'] is True and bm['return_basis'] == 'price_return'
        assert '不可直接解释为选股能力' in bm['disclosure']

        # Local tool shares exact contract with HTTP route using same snapshot_id!
        token = db.request_owner.set(owner)
        try:
            tool_perf = invoke_local_tool('get_performance', {**params, 'snapshot_id': perf['snapshot_id']})
            assert tool_perf == perf
            tool_rev = invoke_local_tool('get_review', {
                **params, 'snapshot_id': perf['snapshot_id'], 'granularity': 'month',
            })
            assert tool_rev['snapshot_id'] == perf['snapshot_id']
            assert any(c['metric'] == 'max_drawdown' for c in tool_rev['data']['conclusions'])
        finally:
            db.request_owner.reset(token)
    finally:
        event.remove(db.engine, 'before_cursor_execute', sql_ro)

    # 3. Residual exceeding tolerance MUST block deterministic ranking!
    _write_days(owner, 'USD', [
        {'date': '2026-06-01', 'open': '1000', 'close': '1010', 'net_pnl': '10', 'price_pnl': '10',
         'assets': [{'asset_key': 'stock:US:USD:BAD', 'symbol': 'BAD', 'market': 'US', 'pnl': '2'}]},
        {'date': '2026-06-02', 'open': '1010', 'close': '1010', 'net_pnl': '0', 'price_pnl': '0',
         'assets': [{'asset_key': 'stock:US:USD:BAD', 'symbol': 'BAD', 'market': 'US', 'pnl': '0'}]},
    ])
    attr_bad = client.get('/api/analytics/attribution', params={
        'from': '2026-06-01', 'to': '2026-06-02', 'currency': 'USD',
    }).json()
    assert attr_bad['data']['ranking_reliable'] is False
    assert attr_bad['data']['ranking_blocked_reason'] is not None
