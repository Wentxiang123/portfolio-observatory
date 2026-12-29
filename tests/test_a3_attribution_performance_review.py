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


def _seed_section_1_3_ledger_events(owner: str, acct_id: str) -> None:
    """Seed Section 1.3 synthetic ledger: Oct 31 opening state (Cash 3500, AAA 100@40, BBB 50@50 = 10000)
    and Nov 12 / Nov 24 flows (Deposit 2000, Buy AAA 50@40 fee 2, Sell AAA 50@38 fee 1, Div 15, Fee 5)."""
    bj = pnl_calendar.BJ_TZ
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Synth USD', platform='ibkr', currency='USD'))
        for sym in ('AAA', 'BBB'):
            s.add(db.Instrument(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, symbol=sym,
                currency='USD', asset_type='stock', market='US', provider_symbol=sym, enabled=1,
            ))
        bat = db.Batch(
            id=str(uuid4()), owner_id=owner, account_id=acct_id,
            filename='synth_1_3.csv', sha256='8' * 64, storage_key='synth_1_3.csv',
            status='committed', version=2, payload={},
        )
        s.add(bat)
        s.flush()
        events = [
            ('ev_open', datetime(2026, 10, 31, 9, 0, tzinfo=bj), 'OPENING', 'USD', Decimal('10000'), Decimal('1'), Decimal('0')),
            ('ev_init_aaa', datetime(2026, 10, 31, 10, 0, tzinfo=bj), 'BUY', 'AAA', Decimal('100'), Decimal('40'), Decimal('0')),
            ('ev_init_bbb', datetime(2026, 10, 31, 10, 5, tzinfo=bj), 'BUY', 'BBB', Decimal('50'), Decimal('50'), Decimal('0')),
            ('ev_dep', datetime(2026, 11, 12, 9, 0, tzinfo=bj), 'DEPOSIT', 'USD', Decimal('2000'), Decimal('1'), Decimal('0')),
            ('ev_buy_aaa', datetime(2026, 11, 12, 10, 0, tzinfo=bj), 'BUY', 'AAA', Decimal('50'), Decimal('40'), Decimal('2')),
            ('ev_sell_aaa', datetime(2026, 11, 24, 10, 0, tzinfo=bj), 'SELL', 'AAA', Decimal('50'), Decimal('38'), Decimal('1')),
            ('ev_div', datetime(2026, 11, 24, 11, 0, tzinfo=bj), 'DIVIDEND', 'AAA', Decimal('15'), Decimal('1'), Decimal('0')),
            ('ev_fee', datetime(2026, 11, 24, 11, 5, tzinfo=bj), 'FEE', 'USD', Decimal('5'), Decimal('1'), Decimal('0')),
        ]
        for sid, dt, kind, sym, qty, px, fee in events:
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat.id,
                source_id=sid, occurred_at=dt.astimezone(timezone.utc),
                kind=kind, symbol=sym, currency='USD', quantity=qty, price=px,
                fee=fee, fee_currency='USD', active=1, evidence={},
            ))
        lv = s.get(db.Setting, f'ledger:{owner}')
        if lv:
            lv.value = {'n': 1}
        else:
            s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))


def test_8_0_fine_daily_nonzero_commission_attribution_reconciles(owner, monkeypatch):
    """8.0 Step 1: Real pnl_calendar.compute_and_store_day path with non-zero trade commissions (2 + 1 = 3 USD).
    Must reconcile net_pnl = -240, AAA = -310, BBB = +60, cash = +10, ranking_reliable = True, residual = 0."""
    acct_id = str(uuid4())
    _seed_section_1_3_ledger_events(owner, acct_id)
    bj = pnl_calendar.BJ_TZ
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 12, 1))

    # Build intraday bars for Nov 12 and Nov 24 (real pnl_calendar.compute_and_store_day path!)
    d1, d2 = date(2026, 11, 12), date(2026, 11, 24)
    yahoo_cache_d1 = {
        'AAA': (
            [(datetime(2026, 11, 11, 16, 0, tzinfo=bj), Decimal('40')),
             (datetime(2026, 11, 12, 10, 0, tzinfo=bj), Decimal('40')),
             (datetime(2026, 11, 12, 16, 0, tzinfo=bj), Decimal('40'))],
            Decimal('40'),
        ),
        'BBB': (
            [(datetime(2026, 11, 11, 16, 0, tzinfo=bj), Decimal('50')),
             (datetime(2026, 11, 12, 16, 0, tzinfo=bj), Decimal('50'))],
            Decimal('50'),
        ),
    }
    yahoo_cache_d2 = {
        'AAA': (
            [(datetime(2026, 11, 23, 16, 0, tzinfo=bj), Decimal('40')),
             (datetime(2026, 11, 24, 10, 0, tzinfo=bj), Decimal('38')),
             (datetime(2026, 11, 24, 16, 0, tzinfo=bj), Decimal('37.93'))],
            Decimal('40'),
        ),
        'BBB': (
            [(datetime(2026, 11, 23, 16, 0, tzinfo=bj), Decimal('50')),
             (datetime(2026, 11, 24, 16, 0, tzinfo=bj), Decimal('51.20'))],
            Decimal('50'),
        ),
    }

    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            portfolio = pnl_calendar.load_portfolio(s)
            hv = pnl_calendar.build_holding_view(s, portfolio)
            hv['ledger_version'] = portfolio.get('ledger_version')
            mh = pnl_calendar.manual_history(s)
            res_d1 = pnl_calendar.compute_and_store_day(s, owner, d1, hv, mh, yahoo_cache_d1, currency_filter='USD', force=True)
            assert res_d1['USD']['status'] == 'final', res_d1['USD'].get('assets')
            res_d2 = pnl_calendar.compute_and_store_day(s, owner, d2, hv, mh, yahoo_cache_d2, currency_filter='USD', force=True)
            assert res_d2['USD']['status'] == 'final', res_d2['USD']
            # Fill intermediate flat days Nov 13..23 with zero-PnL daily docs so full range Nov 12..24 is contiguous
            for off in range(1, (d2 - d1).days):
                mid = d1 + timedelta(days=off)
                prev_m = mid - timedelta(days=1)
                mid_cache = {
                    'AAA': (
                        [(datetime(prev_m.year, prev_m.month, prev_m.day, 16, 0, tzinfo=bj), Decimal('40')),
                         (datetime(mid.year, mid.month, mid.day, 16, 0, tzinfo=bj), Decimal('40'))],
                        Decimal('40'),
                    ),
                    'BBB': (
                        [(datetime(prev_m.year, prev_m.month, prev_m.day, 16, 0, tzinfo=bj), Decimal('50')),
                         (datetime(mid.year, mid.month, mid.day, 16, 0, tzinfo=bj), Decimal('50'))],
                        Decimal('50'),
                    ),
                }
                res_m = pnl_calendar.compute_and_store_day(s, owner, mid, hv, mh, mid_cache, currency_filter='USD', force=True)
                assert res_m['USD']['status'] in {'final', 'closed'}, (mid, res_m['USD'])
    finally:
        db.request_owner.reset(tok)

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    attr = client.get('/api/analytics/attribution', params={
        'from': d1.isoformat(), 'to': d2.isoformat(), 'currency': 'USD',
    }).json()
    assert attr['status'] == 'complete', attr
    data = attr['data']
    assert Decimal(data['net_pnl']) == Decimal('-240')
    assert data['ranking_reliable'] is True, f"blocked: {data.get('ranking_blocked_reason')}"
    by_sym = {it['label']: Decimal(it['pnl']) for it in data['by_asset'] if it['kind'] == 'asset'}
    assert by_sym['AAA'] == Decimal('-310')
    assert by_sym['BBB'] == Decimal('60')
    assert Decimal(data['cash_contribution']) == Decimal('10')
    assert not any(it['kind'] == 'residual' and Decimal(it['pnl']) != 0 for it in data['by_asset'])

    # Display currency conversion with fixed FX = 7: price_pnl=-1750, cash=+70 (div 105 - fee 35), net_pnl=-1680, unattr=0, fx=0!
    with db.Session.begin() as s:
        for off in range(-1, (d2 - d1).days + 1):
            fx_d = d1 + timedelta(days=off)
            s.merge(db.Setting(
                key=f'fx_hist:{fx_d.isoformat()}',
                value={'date': fx_d.isoformat(), 'base': 'USD', 'rates': {'USD': '1', 'CNY': '7'}, 'is_estimated': False, 'source': 'test_fixed_fx'},
            ))
    attr_fx7 = client.get('/api/analytics/attribution', params={
        'from': d1.isoformat(), 'to': d2.isoformat(), 'currency': 'USD', 'display_currency': 'CNY',
    }).json()
    dc7 = attr_fx7['data']['display_conversion']
    assert dc7['available'] is True, dc7
    assert Decimal(dc7['price_pnl']) == Decimal('-1750')
    assert Decimal(dc7['dividends']) == Decimal('105')
    assert Decimal(dc7['other_fees']) == Decimal('35')
    assert Decimal(dc7['net_pnl']) == Decimal('-1680')
    assert Decimal(dc7['unattributed_pnl']) == Decimal('0')
    assert Decimal(dc7['fx_pnl']) == Decimal('0')

    # Variable FX (7.0 -> 7.2 across the period): per-day conversion still reconciles with zero unattributed_pnl!
    with db.Session.begin() as s:
        s.merge(db.Setting(
            key=f'fx_hist:{d2.isoformat()}',
            value={'date': d2.isoformat(), 'base': 'USD', 'rates': {'USD': '1', 'CNY': '7.2'}, 'is_estimated': False, 'source': 'test_var_fx'},
        ))
    attr_fxv = client.get('/api/analytics/attribution', params={
        'from': d1.isoformat(), 'to': d2.isoformat(), 'currency': 'USD', 'display_currency': 'CNY',
    }).json()
    dcv = attr_fxv['data']['display_conversion']
    assert dcv['available'] is True, dcv
    assert Decimal(dcv['unattributed_pnl']) == Decimal('0')
    assert Decimal(dcv['fx_pnl']) != Decimal('0')


def test_8_0_backfill_and_mixed_fine_backfill_reconcile_without_double_deduction(owner, monkeypatch):
    """8.0: Real a2_daily_backfill path AND mixed continuous fine + backfill days both yield
    net_pnl = -240, AAA = -310, BBB = +60, cash = +10, residual = 0, ranking_reliable = True."""
    from app.analytics import backfill as bf_mod

    acct_id = str(uuid4())
    _seed_section_1_3_ledger_events(owner, acct_id)
    bj = pnl_calendar.BJ_TZ
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 12, 1))

    d1, d2 = date(2026, 11, 12), date(2026, 11, 24)
    # Seed historical_price_bars for AAA & BBB across Oct 30 .. Nov 24
    with db.Session.begin() as s:
        for off in range((d2 - date(2026, 10, 30)).days + 1):
            cur_d = date(2026, 10, 30) + timedelta(days=off)
            if cur_d.weekday() >= 5:
                continue
            aaa_c = Decimal('37.93') if cur_d == d2 else Decimal('40')
            bbb_c = Decimal('51.20') if cur_d == d2 else Decimal('50')
            for sym, px in (('AAA', aaa_c), ('BBB', bbb_c)):
                s.add(db.HistoricalPriceBar(
                    market='US', symbol=sym, currency='USD',
                    trading_date=cur_d, business_date_bj=cur_d, close_price=px, price_basis='unadjusted_close',
                    source='test_backfill', version=1, is_official=True, is_estimated=False,
                    available_at=datetime(cur_d.year, cur_d.month, cur_d.day, 21, 0, tzinfo=timezone.utc),
                ))

    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            rep = bf_mod.replay_daily_close_range(s, owner, 'USD', d1, d2)
            applied = bf_mod.commit_backfill_shard(s, owner, 'USD', rep['docs_by_day'], force=True)
            assert applied['ok'] is True
    finally:
        db.request_owner.reset(tok)

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    # 1) Pure backfill (a2_daily_backfill) -> NO double-deduction!
    attr_bf = client.get('/api/analytics/attribution', params={'from': d1.isoformat(), 'to': d2.isoformat(), 'currency': 'USD'}).json()
    assert attr_bf['status'] == 'complete', attr_bf
    assert Decimal(attr_bf['data']['net_pnl']) == Decimal('-240')
    assert attr_bf['data']['ranking_reliable'] is True
    by_sym_bf = {it['label']: Decimal(it['pnl']) for it in attr_bf['data']['by_asset'] if it['kind'] == 'asset'}
    assert by_sym_bf['AAA'] == Decimal('-310')
    assert by_sym_bf['BBB'] == Decimal('60')
    assert Decimal(attr_bf['data']['cash_contribution']) == Decimal('10')

    # 2) Mixed path: overwrite d2 (Nov 24, fee=1) with REAL fine pnl_calendar.compute_and_store_day while d1 (Nov 12, fee=2) stays backfill!
    yahoo_cache_d2 = {
        'AAA': (
            [(datetime(2026, 11, 23, 16, 0, tzinfo=bj), Decimal('40')),
             (datetime(2026, 11, 24, 10, 0, tzinfo=bj), Decimal('38')),
             (datetime(2026, 11, 24, 16, 0, tzinfo=bj), Decimal('37.93'))],
            Decimal('40'),
        ),
        'BBB': (
            [(datetime(2026, 11, 23, 16, 0, tzinfo=bj), Decimal('50')),
             (datetime(2026, 11, 24, 16, 0, tzinfo=bj), Decimal('51.20'))],
            Decimal('50'),
        ),
    }
    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            portfolio = pnl_calendar.load_portfolio(s)
            hv = pnl_calendar.build_holding_view(s, portfolio)
            hv['ledger_version'] = portfolio.get('ledger_version')
            mh = pnl_calendar.manual_history(s)
            res_d2 = pnl_calendar.compute_and_store_day(s, owner, d2, hv, mh, yahoo_cache_d2, currency_filter='USD', force=True)
            assert res_d2['USD']['status'] == 'final'
            assert res_d2['USD']['data_source'] == 'pnl_calendar'
    finally:
        db.request_owner.reset(tok)

    attr_mix = client.get('/api/analytics/attribution', params={'from': d1.isoformat(), 'to': d2.isoformat(), 'currency': 'USD'}).json()
    assert attr_mix['status'] == 'complete', attr_mix
    assert Decimal(attr_mix['data']['net_pnl']) == Decimal('-240')
    assert attr_mix['data']['ranking_reliable'] is True
    by_sym_mix = {it['label']: Decimal(it['pnl']) for it in attr_mix['data']['by_asset'] if it['kind'] == 'asset'}
    assert by_sym_mix['AAA'] == Decimal('-310')
    assert by_sym_mix['BBB'] == Decimal('60')
    assert Decimal(attr_mix['data']['cash_contribution']) == Decimal('10')


def test_8_0_counterexamples_unknown_history_overdeduct_cancelling_days_and_b3_v2(owner):
    """8.0 counterexamples:
    - Historical unknown fee basis -> keeps net_pnl, blocks ranking (fee_basis_unknown) & display split.
    - Intentional over-deduction by 3 -> blocks ranking (fee_allocation_mismatch).
    - Opposite-sign daily errors (+5 / -5) -> blocked by per-day identity check.
    - B3 daily_pnl comparison v2 detects single-sided fee-field drift & resets v1 7-day graduation gate."""
    from app import daily_pnl_repo, v3_read_shadow

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1) Historical day with non-zero trade_fees='3' and NO fee_attribution_version / NO a2_daily_backfill
    _write_days(owner, 'USD', [
        {'date': '2026-07-01', 'open': '1000', 'close': '997', 'net_pnl': '-3', 'price_pnl': '0', 'trade_fees': '3',
         'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0'}]},
        {'date': '2026-07-02', 'open': '997', 'close': '997', 'net_pnl': '0', 'price_pnl': '0', 'trade_fees': '0',
         'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0'}]},
    ])
    res_unk = client.get('/api/analytics/attribution', params={
        'from': '2026-07-01', 'to': '2026-07-02', 'currency': 'USD', 'display_currency': 'USD',
    }).json()
    assert Decimal(res_unk['data']['net_pnl']) == Decimal('-3')
    assert res_unk['data']['ranking_reliable'] is False
    assert res_unk['data']['fee_attribution_status'] == 'fee_basis_unknown'
    assert res_unk['data']['display_conversion']['available'] is False
    assert res_unk['data']['display_conversion']['reason_code'] == 'fee_basis_unknown'

    # 2) Intentional over-deduction by 3 (separate_ledger_cash_fee='6' when trade_fees='3') -> fee_allocation_mismatch!
    with db.Session.begin() as s:
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-07-05'),
            value={
                'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar', 'fee_attribution_version': 1,
                'currency': 'USD', 'date': '2026-07-05', 'timezone': 'Asia/Shanghai', 'status': 'final',
                'calculation_version': 2, 'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '1000', 'closing_total': '997', 'net_flow': '0', 'net_pnl': '-3', 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '3', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0', 'opening_cash': '0'},
                'assets': [{
                    'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0',
                    'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee',
                    'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '6', 'fee_evidence_keys': ['ev:1'],
                }],
            },
        ))
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-07-06'),
            value={
                'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar', 'fee_attribution_version': 1,
                'currency': 'USD', 'date': '2026-07-06', 'timezone': 'Asia/Shanghai', 'status': 'final',
                'calculation_version': 2, 'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '997', 'closing_total': '997', 'net_flow': '0', 'net_pnl': '0', 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0', 'opening_cash': '0'},
                'assets': [{
                    'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0',
                    'fee_attribution_version': 1, 'fee_basis': 'zero_fee',
                    'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0', 'fee_evidence_keys': [],
                }],
            },
        ))
    res_over = client.get('/api/analytics/attribution', params={'from': '2026-07-05', 'to': '2026-07-06', 'currency': 'USD'}).json()
    assert res_over['data']['ranking_reliable'] is False
    assert res_over['data']['fee_attribution_status'] == 'fee_allocation_mismatch'

    # 3) Opposite-sign daily errors (+5 on day 1, -5 on day 2) -> total residual is 0, MUST STILL block ranking!
    _write_days(owner, 'USD', [
        {'date': '2026-07-10', 'open': '1000', 'close': '1005', 'net_pnl': '5', 'price_pnl': '0', 'trade_fees': '0',
         'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0'}]},
        {'date': '2026-07-11', 'open': '1005', 'close': '1000', 'net_pnl': '-5', 'price_pnl': '0', 'trade_fees': '0',
         'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0'}]},
    ])
    res_cancel = client.get('/api/analytics/attribution', params={'from': '2026-07-10', 'to': '2026-07-11', 'currency': 'USD'}).json()
    assert res_cancel['data']['ranking_reliable'] is False
    assert '不允许跨日正负抵销' in (res_cancel['data']['ranking_blocked_reason'] or '')

    # 4) B3 comparison v2: single-sided fee-field drift detected & v1 7-day history cannot pass v2 cutover!
    assert v3_read_shadow.get_domain_comparison_version('daily_pnl') == 2
    base_doc = {
        'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar', 'fee_attribution_version': 1,
        'status': 'final', 'calculation_version': 2, 'ledger_version': 1,
        'opening_total': '1000', 'closing_total': '997', 'net_flow': '0', 'net_pnl': '-3', 'pnl': '0', 'unattributed_pnl': '0',
        'ledger_components': {'trade_fees': '3', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
        'assets': [{
            'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'pnl': '0', 'market_value': '1000', 'quantity': '10',
            'status': 'ok', 'is_estimated': False, 'valuation_tier': 'market_quote',
            'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee',
            'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '3', 'fee_evidence_keys': ['ev:1'],
        }],
    }
    assert daily_pnl_repo.compare_daily_pnl_datasets({('USD', '2026-11-12'): base_doc}, {('USD', '2026-11-12'): base_doc})['ok'] is True
    # Single-sided drift on each new field must fail!
    import copy
    for mut in (
        lambda d: d.update({'granularity': 'daily_close'}),
        lambda d: d.update({'data_source': 'a2_daily_backfill'}),
        lambda d: d['assets'][0].update({'fee_basis': 'embedded_trade_fee'}),
        lambda d: d['assets'][0].update({'separate_ledger_cash_fee': None}),
        lambda d: d['assets'][0].pop('embedded_cash_fee'),
        lambda d: d['assets'][0].update({'fee_evidence_keys': ['ev:2']}),
    ):
        drifted = copy.deepcopy(base_doc)
        mut(drifted)
        cmp = daily_pnl_repo.compare_daily_pnl_datasets({('USD', '2026-11-12'): base_doc}, {('USD', '2026-11-12'): drifted})
        assert cmp['ok'] is False and cmp['diff_count'] >= 1

    # v1 already has 7 full observed Beijing days -> v2 starts from 0 days and is NOT cutover-ready!
    with db.Session.begin() as s:
        s.merge(db.Setting(
            key=v3_read_shadow._ledger_key(owner),
            value={
                'daily_pnl': {
                    'versions': {
                        '1': {
                            'total_checks': 7, 'pass_count': 7, 'diff_count': 0,
                            'full_observed_dates': [f'2026-11-0{i}' for i in range(1, 8)],
                        }
                    }
                }
            },
        ))
        status_v2 = v3_read_shadow.get_b3_shadow_status(s, owner)['domains']['daily_pnl']
        assert status_v2['comparison_version'] == 2
        assert status_v2['full_observed_days_count'] == 0
        assert status_v2['ready_for_cutover'] is False

    # 5) Corrupted versioned metadata MUST NEVER fall through to legacy; asset_net_contribution=None & display_conversion unavailable!
    bad_cases = [
        # Unsupported version 99
        {
            'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar', 'fee_attribution_version': 99,
            'currency': 'USD', 'date': '2026-07-20', 'timezone': 'Asia/Shanghai', 'status': 'final',
            'calculation_version': 2, 'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
            'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
            'opening_total': '1000', 'closing_total': '1000', 'net_flow': '0', 'net_pnl': '0', 'pnl': '0', 'unattributed_pnl': '0',
            'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
            'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0', 'fee_attribution_version': 99, 'fee_basis': 'zero_fee', 'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0', 'fee_evidence_keys': []}],
        },
        # fee_basis='excluded_ledger_cash_fee' with empty fee_evidence_keys -> contradiction!
        {
            'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar', 'fee_attribution_version': 1,
            'currency': 'USD', 'date': '2026-07-21', 'timezone': 'Asia/Shanghai', 'status': 'final',
            'calculation_version': 2, 'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
            'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
            'opening_total': '1000', 'closing_total': '997', 'net_flow': '0', 'net_pnl': '-3', 'pnl': '0', 'unattributed_pnl': '0',
            'ledger_components': {'trade_fees': '3', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
            'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0', 'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee', 'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '3', 'fee_evidence_keys': []}],
        },
    ]
    with db.Session.begin() as s:
        for bd in bad_cases:
            s.merge(db.Setting(key=pnl_calendar.day_setting_key(owner, 'USD', bd['date']), value=bd))
    res_corrupt = client.get('/api/analytics/attribution', params={
        'from': '2026-07-20', 'to': '2026-07-21', 'currency': 'USD', 'display_currency': 'USD',
    }).json()
    assert res_corrupt['data']['ranking_reliable'] is False
    assert res_corrupt['data']['asset_net_contribution'] is None
    assert res_corrupt['data']['display_conversion']['available'] is False

    # 6) Unversioned historical backfill: does NOT emit fake '0' for per-asset embedded_cash_fee!
    with db.Session.begin() as s:
        for d_iso in ('2026-07-25', '2026-07-26'):
            s.merge(db.Setting(
                key=pnl_calendar.day_setting_key(owner, 'USD', d_iso),
                value={
                    'schema': 3, 'granularity': 'daily_close', 'data_source': 'a2_daily_backfill',
                    'currency': 'USD', 'date': d_iso, 'timezone': 'Asia/Shanghai', 'status': 'final',
                    'calculation_version': 2, 'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                    'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                    'opening_total': '1000', 'closing_total': '997' if d_iso == '2026-07-25' else '997',
                    'net_flow': '0', 'net_pnl': '-3' if d_iso == '2026-07-25' else '0',
                    'pnl': '-3' if d_iso == '2026-07-25' else '0', 'unattributed_pnl': '0',
                    'ledger_components': {'trade_fees': '3' if d_iso == '2026-07-25' else '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                    'assets': [{'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '-3' if d_iso == '2026-07-25' else '0'}],
                },
            ))
    res_hist_bf = client.get('/api/analytics/attribution', params={'from': '2026-07-25', 'to': '2026-07-26', 'currency': 'USD'}).json()
    aaa_item = next(it for it in res_hist_bf['data']['by_asset'] if it['label'] == 'AAA')
    assert aaa_item['embedded_cash_fee'] is None
    assert aaa_item['separate_ledger_cash_fee'] is None


def test_8_0_symbol_currency_fee_not_double_counted_as_cash_commission(owner, monkeypatch):
    """Real pnl_calendar path: BUY event with fee_currency == symbol (non-settlement currency) must NOT
    be counted as cash trade_fees or separate_ledger_cash_fee."""
    acct_id = str(uuid4())
    bj = pnl_calendar.BJ_TZ
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 12, 1))
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Crypto USD', platform='ibkr', currency='USD'))
        s.add(db.Instrument(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, symbol='AAA',
            currency='USD', asset_type='stock', market='US', provider_symbol='AAA', enabled=1,
        ))
        bat = db.Batch(
            id=str(uuid4()), owner_id=owner, account_id=acct_id,
            filename='sym_fee.csv', sha256='7' * 64, storage_key='sym_fee.csv',
            status='committed', version=2, payload={},
        )
        s.add(bat)
        s.flush()
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat.id,
            source_id='sf_open', occurred_at=datetime(2026, 11, 1, 9, 0, tzinfo=bj).astimezone(timezone.utc),
            kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('5000'), price=Decimal('1'),
            fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat.id,
            source_id='sf_buy', occurred_at=datetime(2026, 11, 12, 10, 0, tzinfo=bj).astimezone(timezone.utc),
            kind='BUY', symbol='AAA', currency='USD', quantity=Decimal('10'), price=Decimal('100'),
            fee=Decimal('0.1'), fee_currency='AAA', active=1, evidence={},
        ))
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))

    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            portfolio = pnl_calendar.load_portfolio(s)
            hv = pnl_calendar.build_holding_view(s, portfolio)
            hv['ledger_version'] = portfolio.get('ledger_version')
            mh = pnl_calendar.manual_history(s)
            y_cache = {
                'AAA': (
                    [(datetime(2026, 11, 11, 16, 0, tzinfo=bj), Decimal('100')),
                     (datetime(2026, 11, 12, 10, 0, tzinfo=bj), Decimal('100')),
                     (datetime(2026, 11, 12, 16, 0, tzinfo=bj), Decimal('100'))],
                    Decimal('100'),
                )
            }
            res = pnl_calendar.compute_and_store_day(s, owner, date(2026, 11, 12), hv, mh, y_cache, currency_filter='USD', force=True)
            doc = res['USD']
            assert Decimal(doc['ledger_components']['trade_fees']) == Decimal('0')
            aaa = next(a for a in doc['assets'] if a['symbol'] == 'AAA')
            assert Decimal(aaa['separate_ledger_cash_fee']) == Decimal('0')
            assert aaa['fee_basis'] == 'zero_fee'
    finally:
        db.request_owner.reset(tok)


def test_8_0_source_granularity_mismatch_and_duplicate_evidence_key_blocked(owner):
    """Strict (data_source, granularity) pair check and same-day duplicate fee_evidence_keys guard."""
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    with db.Session.begin() as s:
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        # Case A: unknown data_source + daily_close (previously slipped through `and` condition!)
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-08-01'),
            value={
                'schema': 3, 'granularity': 'daily_close', 'data_source': 'unknown_custom_src',
                'fee_attribution_version': 1, 'currency': 'USD', 'date': '2026-08-01',
                'timezone': 'Asia/Shanghai', 'status': 'final', 'calculation_version': 2,
                'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '1000', 'closing_total': '997', 'net_flow': '0',
                'net_pnl': '-3', 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '3', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                'assets': [{
                    'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0',
                    'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee',
                    'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '3',
                    'fee_evidence_keys': ['evt:e1'],
                }],
            },
        ))
        # Case B: mismatched pair ('pnl_calendar', 'daily_close')
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-08-02'),
            value={
                'schema': 3, 'granularity': 'daily_close', 'data_source': 'pnl_calendar',
                'fee_attribution_version': 1, 'currency': 'USD', 'date': '2026-08-02',
                'timezone': 'Asia/Shanghai', 'status': 'final', 'calculation_version': 2,
                'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '997', 'closing_total': '997', 'net_flow': '0',
                'net_pnl': '0', 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                'assets': [{
                    'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0',
                    'fee_attribution_version': 1, 'fee_basis': 'zero_fee',
                    'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0',
                    'fee_evidence_keys': [],
                }],
            },
        ))
        # Case C: two different assets on the same day reusing the SAME fee_evidence_key
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-08-05'),
            value={
                'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar',
                'fee_attribution_version': 1, 'currency': 'USD', 'date': '2026-08-05',
                'timezone': 'Asia/Shanghai', 'status': 'final', 'calculation_version': 2,
                'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '1000', 'closing_total': '996', 'net_flow': '0',
                'net_pnl': '-4', 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '4', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                'assets': [
                    {
                        'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '0',
                        'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee',
                        'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '2',
                        'fee_evidence_keys': ['evt:shared_dup_key'],
                    },
                    {
                        'asset_key': 'stock:US:USD:BBB', 'symbol': 'BBB', 'market': 'US', 'pnl': '0',
                        'fee_attribution_version': 1, 'fee_basis': 'excluded_ledger_cash_fee',
                        'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '2',
                        'fee_evidence_keys': ['evt:shared_dup_key'],
                    },
                ],
            },
        ))

    r_a = client.get('/api/analytics/attribution', params={
        'from': '2026-08-01', 'to': '2026-08-01', 'currency': 'USD', 'display_currency': 'USD',
    }).json()
    assert r_a['data']['ranking_reliable'] is False
    assert r_a['data']['fee_attribution_status'] == 'fee_basis_unknown'
    assert r_a['data']['asset_net_contribution'] is None
    assert r_a['data']['display_conversion']['available'] is False

    r_b = client.get('/api/analytics/attribution', params={
        'from': '2026-08-02', 'to': '2026-08-02', 'currency': 'USD',
    }).json()
    assert r_b['data']['ranking_reliable'] is False
    assert r_b['data']['fee_attribution_status'] == 'fee_basis_unknown'

    r_c = client.get('/api/analytics/attribution', params={
        'from': '2026-08-05', 'to': '2026-08-05', 'currency': 'USD', 'display_currency': 'USD',
    }).json()
    assert r_c['data']['ranking_reliable'] is False
    assert r_c['data']['fee_attribution_status'] == 'fee_allocation_mismatch'
    assert r_c['data']['asset_net_contribution'] is None
    assert r_c['data']['display_conversion']['available'] is False


def test_8_0_manual_position_action_embedded_fee_real_path(owner, monkeypatch):
    """Real POST /api/position-actions + pnl_calendar path: manual position_action (buy_external) with non-zero cash fee
    produces fee_basis='embedded_trade_fee', non-empty fee_evidence_keys, and reconciled attribution."""
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    acct_id = str(uuid4())
    bj = pnl_calendar.BJ_TZ
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 12, 1))
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Manual PA USD', platform='manual', currency='USD'))
        s.add(db.Instrument(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, symbol='AAA',
            currency='USD', asset_type='stock', market='US', provider_symbol='AAA', enabled=1,
        ))
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))

    pa_resp = client.post('/api/position-actions', json={
        'account_id': acct_id,
        'currency': 'USD',
        'symbol': 'AAA',
        'asset_type': 'stock',
        'market': 'US',
        'action_type': 'buy_external',
        'occurred_at': '2026-11-12T11:00:00+08:00',
        'quantity': '10',
        'price': '100',
        'fee': '5',
        'note': 'manual buy with fee',
    })
    assert pa_resp.status_code == 200, pa_resp.text

    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            portfolio = pnl_calendar.load_portfolio(s)
            hv = pnl_calendar.build_holding_view(s, portfolio)
            hv['ledger_version'] = portfolio.get('ledger_version')
            mh = pnl_calendar.manual_history(s)
            y_cache = {
                'AAA': (
                    [(datetime(2026, 11, 11, 16, 0, tzinfo=bj), Decimal('100')),
                     (datetime(2026, 11, 12, 11, 0, tzinfo=bj), Decimal('100')),
                     (datetime(2026, 11, 12, 16, 0, tzinfo=bj), Decimal('102'))],
                    Decimal('102'),
                )
            }
            res = pnl_calendar.compute_and_store_day(s, owner, date(2026, 11, 12), hv, mh, y_cache, currency_filter='USD', force=True)
            doc = res['USD']
            aaa = next(a for a in doc['assets'] if a['symbol'] == 'AAA')
            assert aaa['fee_attribution_version'] == 1
            assert aaa['fee_basis'] == 'embedded_trade_fee'
            assert Decimal(aaa['embedded_cash_fee']) == Decimal('5')
            assert Decimal(aaa['separate_ledger_cash_fee']) == Decimal('0')
            assert any(k.startswith('pa_intraday:') for k in aaa['fee_evidence_keys'])
    finally:
        db.request_owner.reset(tok)

    attr = client.get('/api/analytics/attribution', params={
        'from': '2026-11-12', 'to': '2026-11-12', 'currency': 'USD',
    }).json()
    assert attr['data']['fee_attribution_status'] == 'verified'
    assert attr['data']['ranking_reliable'] is True
    assert Decimal(attr['data']['reconcile_diff']) == Decimal('0')
    assert Decimal(attr['data']['asset_net_contribution']) == Decimal(attr['data']['net_pnl'])
    aaa_attr = next(it for it in attr['data']['by_asset'] if it['label'] == 'AAA')
    assert aaa_attr['fee_basis'] == 'embedded_trade_fee'
    assert Decimal(aaa_attr['embedded_cash_fee']) == Decimal('5')
    assert Decimal(aaa_attr['separate_ledger_cash_fee']) == Decimal('0')
