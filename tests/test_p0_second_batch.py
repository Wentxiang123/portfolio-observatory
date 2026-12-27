"""Second-batch regression checks with synthetic ledger, prices and FX only."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_a3_attribution_performance_review import _write_days
from app import db, fx, main, pnl_calendar
from app.analytics import performance as perf
from app.outbound_http import OutboundHttpError


@pytest.fixture
def ctx(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    return owner, TestClient(main.app, client=('127.0.0.1', 50000))


def query(client, path, start, end, **opts):
    p = {'from': start, 'to': end, 'currency': 'USD', **opts}
    res = client.get('/api/analytics/' + path, params=p)
    assert res.status_code == 200, res.text
    return res.json()


def rates(day, **extra):
    return dict(date=day, fx_as_of_date=day, as_of=day+'T00:00:00+00:00', source='synthetic',
                base='USD', rates=dict(USD='1', CNY='7.2', **extra))


@pytest.mark.parametrize('raw', [None, '', '2026-05-05T00:00:00Z', '20260505',
                                 '2026-02-30', '2026-05-06', '2026-04-27'])
def test_reject_undated_or_invalid_fixing(monkeypatch, raw):
    reply = {'rates': {'CNY': '7.2'}, 'base': 'USD'}
    if raw is not None:
        reply['date'] = raw
    monkeypatch.setattr(fx, '_http_get_json', lambda *a, **kw: reply)
    monkeypatch.setattr(fx, '_fetch_okx_historical_stablecoin_rate', lambda *a: '1')
    with pytest.raises(OutboundHttpError) as err:
        fx.fetch_historical_fx_day(date(2026, 5, 5))
    assert err.value.kind == 'format_changed'


def test_fallback_window_measured_from_real_fixing(ctx):
    stamp = date(2014, 5, 10)
    with db.Session.begin() as s:
        snap = rates('2014-05-03')
        snap.update(date=stamp.isoformat(), is_estimated=True)
        fx.save_historical_fx_day(s, stamp, snap)
    with db.Session() as s:
        assert fx.get_historical_fx_rates(s, stamp)['fx_as_of_date'] == '2014-05-03'
        assert fx.get_historical_fx_rates(s, stamp + timedelta(days=1)) is None


def test_reject_next_day_fixing_even_if_cache_key_is_correct(ctx):
    stamp = date(2014, 6, 11)
    snap = rates(stamp.isoformat())
    snap['as_of'] = '2014-06-12T12:00:00+08:00'
    with db.Session.begin() as s:
        with pytest.raises(ValueError):
            fx.save_historical_fx_day(s, stamp, snap)
        assert s.get(db.Setting, fx.FX_HIST_PREFIX + stamp.isoformat()) is None


@pytest.mark.parametrize('last', [1100, 1155])
def test_excess_uses_only_common_close_interval(ctx, monkeypatch, last):
    owner, client = ctx
    dates = ['2026-05-04', '2026-05-05', '2026-05-06']
    _write_days(owner, 'USD', [
        dict(date=dates[0], open=1000, close=1100, net_pnl=100),
        dict(date=dates[1], open=1100, close=1100, net_pnl=0),
        dict(date=dates[2], open=1100, close=last, net_pnl=last-1100)])
    monkeypatch.setattr(perf, '_load_benchmark_returns_readonly',
                        lambda *a: ({d: D(100) for d in dates[1:]}, dates[1:]))
    p = query(client, 'performance', dates[0], dates[-1], benchmark='SP500')['data']
    assert D(p['twr']) == D(last)/1000 - 1
    b = p['benchmark']
    assert D(b['portfolio_common_return']) == D(last)/1100 - 1
    assert D(b['excess_return']) == D(last)/1100 - 1


def add_events(owner, records):
    aid, bid = str(uuid4()), str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=aid, owner_id=owner, name='Synthetic', platform='IBKR', currency='USD'))
        s.add(db.Batch(id=bid, owner_id=owner, account_id=aid, filename='test.csv', sha256=uuid4().hex,
                       storage_key='sample', status='committed', version=1, payload={}))
        for i, (day, kind, qty, price, fee, fee_cur, evidence) in enumerate(records):
            s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=aid, batch_id=bid, source_id=str(i),
                           occurred_at=datetime.fromisoformat(day).replace(hour=1+i, tzinfo=timezone.utc),
                           kind=kind, symbol='USD' if kind in ('DEPOSIT','WITHDRAWAL') else 'ABC',
                           currency='USD', quantity=D(qty), price=D(price), fee=D(fee), fee_currency=fee_cur,
                           active=1, evidence=evidence))


@pytest.mark.parametrize('buy_in_period', [True, False])
def test_missing_foreign_fee_never_classifies_profit(ctx, buy_in_period):
    owner, client = ctx
    buy, sell = '2015-03-02', '2015-03-03'
    add_events(owner, [(buy, 'BUY', 1, 100, 80, 'HKD', {}), (sell, 'SELL', 1, 101, 0, 'USD', {})])
    result = query(client, 'behavior', buy if buy_in_period else sell, sell)
    data = result['data']
    assert data['total_realized_pnl'] is None
    assert data['fee_to_profit_ratio'] is None
    assert data['total_executed_trades'] == 1 + int(buy_in_period)
    assert result['warnings']
    if buy_in_period:
        assert data['total_fees'] is None
        assert D(data['fees_by_currency']['HKD']) == 80
        assert 'HKD' in data['unconverted_fee_currencies']


def test_foreign_fee_converted_on_purchase_day(ctx):
    owner, client = ctx
    buy, sell = '2015-06-01', '2015-06-02'
    with db.Session.begin() as s:
        fx.save_historical_fx_day(s, date.fromisoformat(buy), rates(buy, HKD='8'))
        fx.save_historical_fx_day(s, date.fromisoformat(sell), rates(sell, HKD='10'))
    add_events(owner, [(buy, 'BUY', 1, 100, 80, 'HKD', {}), (sell, 'SELL', 1, 101, 0, 'USD', {})])
    result = query(client, 'behavior', buy, sell)['data']
    assert D(result['total_fees']) == 10
    assert D(result['total_realized_pnl']) == -9


@pytest.mark.parametrize('withdraw', [100, 40])
def test_same_day_opposing_flows_from_ledger(ctx, withdraw):
    owner, client = ctx
    day = '2025-04-16'
    add_events(owner, [(day, 'DEPOSIT', 100, 1, 0, 'USD', {'fx_rate':'7.00','fx_currency':'CNY'}),
                       (day, 'WITHDRAWAL', withdraw, 1, 0, 'USD', {'fx_rate':'7.30','fx_currency':'CNY'})])
    _write_days(owner, 'USD', [dict(date=day, open=1000, close=1100-withdraw, flow=100-withdraw, net_pnl=0)])
    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            start = datetime.fromisoformat(day).replace(tzinfo=timezone(timedelta(hours=8)))
            for d in (start.date()-timedelta(days=1), start.date()):
                fx.save_historical_fx_day(s, d, rates(d.isoformat()))
            flows = pnl_calendar.collect_day_external_flows(s, owner, 'USD', start, start+timedelta(days=1))
            assert len(flows) == 2
            row = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', day))
            row.value = dict(row.value, external_flows=flows)
    finally:
        db.request_owner.reset(tok)
    result = query(client, 'attribution', day, day, display_currency='CNY')['data']
    assert D(result['net_pnl']) == 0
    conv = result['display_conversion']
    assert conv['available']
    assert conv['evidenced_flow_count'] == 2 and not conv['flow_conversion_estimated']
    assert D(conv['net_flow']) == 700 - withdraw*D('7.30')
    assert D(conv['net_pnl']) == D(conv['fx_pnl']) == 20 + withdraw*D('0.1')
    assert D(conv['closing']) - D(conv['opening']) - D(conv['net_flow']) == D(conv['net_pnl'])
    with db.Session() as s:
        doc = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', day)).value
        detail = pnl_calendar.build_portfolio_day_detail(s, owner, date.fromisoformat(day), 'CNY', {'USD': doc})
        for field in ('net_flow', 'fx_pnl', 'net_pnl'):
            assert D(detail[field]) == D(conv[field])


def test_bad_fixing_does_not_replace_cache(ctx, monkeypatch):
    from app import research_jobs

    owner, _ = ctx
    day = '2016-03-03'
    with db.Session.begin() as s:
        fx.save_historical_fx_day(s, date.fromisoformat(day), rates(day))
    monkeypatch.setattr(fx, '_http_get_json', lambda *a, **kw: {'base': 'USD', 'rates': {'CNY': 9}})
    monkeypatch.setattr(fx, '_fetch_okx_historical_stablecoin_rate', lambda *a: '1')
    job, _ = research_jobs.enqueue_fx_history_refresh_job(owner, date_from=day, date_to=day, force=True)
    assert research_jobs.run_research_job_once(job_id_filter=job.id)
    row = research_jobs.get_research_job(owner, job.id)
    assert row.error_code == 'format_changed' and row.status == 'failed'
    with db.Session() as s:
        assert fx.get_historical_fx_rates(s, date.fromisoformat(day))['rates']['CNY'] == '7.2'


@pytest.mark.parametrize('reason', ['missing_rate', 'wrong_currency', 'sum_mismatch', 'source_currency', 'nonfinite'])
def test_unverified_flows_preserve_original_currency(ctx, reason):
    owner, client = ctx
    day = '2025-04-21'
    _write_days(owner, 'USD', [dict(date=day, open=1000, close=1001, flow=0, net_pnl=1)])
    flows = [dict(amount='100', currency='USD', fx_rate='7', fx_currency='CNY',
                  source='ledger', occurred_at=day+'T10:00:00+08:00'),
             dict(amount='-100', currency='USD', fx_rate='7.3', fx_currency='CNY',
                  source='ledger', occurred_at=day+'T11:00:00+08:00')]
    if reason == 'missing_rate':
        del flows[1]['fx_rate']
    elif reason == 'wrong_currency':
        flows[1]['fx_currency'] = 'EUR'
    elif reason == 'source_currency':
        flows[1]['currency'] = 'EUR'
    elif reason == 'nonfinite':
        flows[1]['fx_rate'] = 'NaN'
    else:
        flows[1]['amount'] = '-50'
    with db.Session.begin() as s:
        for d in ('2025-04-20', day):
            fx.save_historical_fx_day(s, date.fromisoformat(d), rates(d))
        row = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', day))
        row.value = dict(row.value, external_flows=flows)
    result = query(client, 'attribution', day, day, display_currency='CNY')['data']
    assert D(result['net_pnl']) == 1
    conv = result['display_conversion']
    assert not conv['available'] and conv['reason_code'] and conv['net_pnl'] is None
    with db.Session() as s:
        doc = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', day)).value
        detail = pnl_calendar.build_portfolio_day_detail(s, owner, date.fromisoformat(day), 'CNY', {'USD': doc})
        assert detail['net_pnl'] is None and not detail['is_complete_portfolio']


def test_legacy_single_net_flow_is_marked_estimated(ctx):
    owner, client = ctx
    day = '2025-04-24'
    _write_days(owner, 'USD', [dict(date=day, open=1000, close=1100, flow=100, net_pnl=0)])
    with db.Session.begin() as s:
        for d in ('2025-04-23', day):
            fx.save_historical_fx_day(s, date.fromisoformat(d), rates(d))
    dc = query(client, 'attribution', day, day, display_currency='CNY')['data']['display_conversion']
    assert dc['available'] and dc['flow_conversion_estimated']
    assert dc['legacy_net_flow_days'] == 1 and D(dc['net_flow']) == 720
