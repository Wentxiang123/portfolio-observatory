"""H4 cutover and rollback with synthetic data in the isolated PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
from app import db, main, pnl_calendar, v3_read_shadow as b3, v3_relational
from app.v3_models import DailyPnlAssetRow, DailyPnlRow

DAY = date(2026, 11, 15)
SCOPE = {'from': DAY.isoformat(), 'to': DAY.isoformat(), 'currency': 'USD'}
SWITCH = '/api/system/b3-read-switch'
CHECK = '/api/system/b3-shadow-check'
STATUS = '/api/system/b3-shadow-status'
CALENDAR = {'domain': 'daily_pnl'}


def daily_doc(day=DAY):
    return {
        'schema': 3, 'date': day.isoformat(), 'currency': 'USD', 'timezone': 'Asia/Shanghai',
        'status': 'final', 'is_provisional': False, 'is_estimated': False,
        'calendar_degraded': False, 'settlement_allowed': True, 'cash_conflict': False,
        'calculation_version': 2, 'ledger_version': 4, 'missing_count': 0,
        'total_count': 1, 'covered_count': 1, 'closed_count': 0,
        'opening_total': '1000', 'closing_total': '1004.20', 'net_flow': '0',
        'pnl': '0', 'net_pnl': '4.20', 'unattributed_pnl': '0',
        'ledger_components': {'dividends': '4.20', 'standalone_fees': '0',
                              'withholding_tax': '0', 'trade_fees': '0', 'opening_cash': '0'},
        'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV',
                    'pnl': '0', 'close_val': '500', 'status': 'final'}],
        'timeline': [], 'notes': [],
    }


@pytest.fixture
def portfolio(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    for domain in ('TRADES', 'DAILY_PNL', 'LIVE_TODAY', 'HISTORY_CURVES'):
        monkeypatch.delenv('V3_READ_MODE_' + domain, raising=False)
    with db.Session.begin() as session:
        session.add(db.Setting(key='ledger:' + owner, value={'n': 4}))
        key = pnl_calendar.day_setting_key(owner, 'USD', DAY.isoformat())
        session.add(db.Setting(key=key, value=daily_doc()))
        assert v3_relational.sync_daily_pnl_v3(session, owner, 'USD', DAY, daily_doc())
    return owner, TestClient(main.app, client=('127.0.0.1', 50000))


def check_day(client):
    response = client.post(CHECK, params=CALENDAR)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['domain'] == 'daily_pnl' and result['read_only_verified']
    return result


def set_calendar(client, mode):
    return client.put(SWITCH, json={**CALENDAR, 'mode': mode})


def test_daily_cutover_frozen_source_and_rollback(portfolio, monkeypatch):
    owner, client = portfolio
    assert set_calendar(client, 'v3').status_code in (409, 422)
    initial = client.get('/api/analytics/coverage', params=SCOPE).json()
    assert initial['source'] == 'legacy'
    clock = datetime(2026, 11, 16, 15, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(b3, 'now', lambda: clock)
    for _ in range(7):
        assert check_day(client)['ok']
        clock += timedelta(days=1)
    domains = client.get(STATUS).json()['domains']
    assert domains['daily_pnl']['ready_for_cutover'] and not domains['trades']['ready_for_cutover']
    assert set_calendar(client, 'v3').status_code == 200
    monkeypatch.setenv('V3_READ_MODE_DAILY_PNL', 'v3')
    assert set_calendar(client, 'legacy').json()['switches']['daily_pnl'] == 'legacy'
    assert client.get(STATUS).json()['switches']['daily_pnl'] == 'legacy'
    assert set_calendar(client, 'v3').status_code == 200
    key = pnl_calendar.day_setting_key(owner, 'USD', DAY.isoformat())
    with db.Session.begin() as session:
        session.delete(session.get(db.Setting, key))
    response = client.get('/api/analytics/attribution', params=SCOPE).json()
    assert response['source'] == 'v3' and Decimal(response['data']['net_pnl']) == Decimal('4.20')
    frozen = client.get('/api/analytics/attribution', params={**SCOPE, 'snapshot_id': initial['snapshot_id']})
    assert frozen.json()['source'] == 'legacy'
    assert not check_day(client)['ok']
    assert client.get(STATUS).json()['switches']['daily_pnl'] == 'legacy'
    assert set_calendar(client, 'legacy').status_code == 200
    assert client.get('/api/analytics/coverage', params=SCOPE).json()['coverage']['covered_days'] == 0
    assert set_calendar(client, 'v3').status_code in (409, 422)
    monkeypatch.setenv('LOCAL_OWNER', str(uuid4()))
    other = client.get(STATUS).json()
    assert other['domains']['daily_pnl']['total_checks'] == 0
    assert other['switches']['daily_pnl'] == 'legacy'


@pytest.mark.parametrize('fault', ['missing_day', 'null', 'amount', 'quality', 'version',
                                   'asset_key', 'asset_amount', 'missing_asset'])
def test_daily_faults(portfolio, fault):
    owner, client = portfolio
    assert check_day(client)['ok']
    with db.Session.begin() as session:
        row = session.get(DailyPnlRow, (owner, 'USD', DAY))
        asset = session.scalar(select(DailyPnlAssetRow).where(DailyPnlAssetRow.owner_id == owner))
        if fault == 'missing_day':
            session.delete(row)
        elif fault == 'null':
            row.net_flow = None
        elif fault == 'amount':
            row.net_pnl = Decimal('4.21')
        elif fault == 'quality':
            row.payload = {**row.payload, 'is_estimated': True}
        elif fault == 'version':
            row.payload = {**row.payload, 'ledger_version': 3}
        elif fault == 'asset_key':
            asset.asset_key = 'wrong'
        elif fault == 'asset_amount':
            asset.market_value = Decimal('501')
        else:
            session.delete(asset)
    result = check_day(client)
    assert not result['ok'] and result['diff_count'] > 0 and result['diffs']


def test_concurrent_checks_and_unsupported_domains(portfolio):
    owner, client = portfolio
    for domain in ('history_curves', 'live_today'):
        for mode in ('shadow', 'v3'):
            assert client.put(SWITCH, json={'domain': domain, 'mode': mode}).status_code in (409, 422)
    with ThreadPoolExecutor(max_workers=4) as pool:
        checks = list(pool.map(check_day, [client] * 8))
    assert all(check['ok'] for check in checks)
    status = client.get(STATUS).json()['domains']['daily_pnl']
    assert status['total_checks'] == 8 and status['observed_days_count'] == 1
    assert not status['ready_for_cutover']


def test_pre_h4_observations_cannot_graduate_new_reader(portfolio, monkeypatch):
    owner, client = portfolio
    legacy = {'trades': {'observed_dates': [f'2026-10-0{i}' for i in range(1, 8)],
                         'observed_days_count': 7, 'total_checks': 7, 'diff_count': 0}}
    with db.Session.begin() as session:
        session.add(db.Setting(key=b3._ledger_key(owner), value=legacy))
    trades = client.get(STATUS).json()['domains']['trades']
    assert not trades['ready_for_cutover']
    assert trades['version_history']['0']['total_checks'] == 7
    monkeypatch.setenv('V3_READ_MODE_TRADES', 'v3')
    assert client.get(STATUS).json()['switches']['trades'] != 'v3'
    rollback = client.put(SWITCH, json={'domain': 'trades', 'mode': 'legacy'})
    assert rollback.status_code == 200 and rollback.json()['switches']['trades'] == 'legacy'


def test_fault_cannot_be_erased_by_clean_recheck(portfolio, monkeypatch):
    owner, client = portfolio
    with db.Session.begin() as session:
        session.get(DailyPnlRow, (owner, 'USD', DAY)).net_pnl = None
    assert not check_day(client)['ok']
    with db.Session.begin() as session:
        assert v3_relational.sync_daily_pnl_v3(session, owner, 'USD', DAY, daily_doc())
    clock = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(b3, 'now', lambda: clock)
    for _ in range(7):
        assert check_day(client)['ok']
        clock += timedelta(days=1)
    domain = client.get(STATUS).json()['domains']['daily_pnl']
    assert domain['diff_count'] > 0 and not domain['ready_for_cutover']
    assert set_calendar(client, 'v3').status_code in (409, 422)
    old_version = domain['comparison_version']
    monkeypatch.setitem(b3.DOMAIN_COMPARISON_VERSIONS, 'daily_pnl', old_version + 1)
    assert check_day(client)['ok']
    revised = client.get(STATUS).json()['domains']['daily_pnl']
    assert revised['full_observed_days_count'] == 1 and not revised['ready_for_cutover']
    assert revised['version_history'][str(old_version)]['diff_history']


def test_beijing_midnight_and_other_owner_are_independent(portfolio, monkeypatch):
    owner, client = portfolio
    with db.Session.begin() as session:
        assert v3_relational.sync_daily_pnl_v3(session, str(uuid4()), 'USD', DAY, daily_doc())
    clock = datetime(2026, 11, 1, 15, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(b3, 'now', lambda: clock)
    assert check_day(client)['ok']
    clock += timedelta(minutes=1)
    assert check_day(client)['ok']
    status = client.get(STATUS).json()['domains']['daily_pnl']
    assert status['full_observed_dates'] == ['2026-11-01', '2026-11-02']
    assert status['legacy_p95_ms'] is not None and status['v3_p95_ms'] is not None


def test_backfill_failure_rolls_back_both_sources(portfolio, monkeypatch):
    owner, client = portfolio
    second = DAY + timedelta(days=1)
    docs = [('USD', DAY, {**daily_doc(), 'closing_total': '999'}),
            ('USD', second, daily_doc(second))]
    sync = v3_relational.sync_daily_pnl_v3

    def fail_second(session, identity, currency, day, doc, **kwargs):
        if str(day) == second.isoformat():
            return False
        return sync(session, identity, currency, day, doc, **kwargs)

    monkeypatch.setattr(v3_relational, 'sync_daily_pnl_v3', fail_second)
    with db.Session.begin() as session:
        with pytest.raises(v3_relational.DailyPnlSyncError):
            pnl_calendar.write_daily_pnl_backfill_shard(session, owner, docs)
        # Commit the outer transaction to verify the savepoint protected the whole shard.
        session.add(db.Setting(key='marker:' + owner, value={'ok': True}))
    with db.Session() as session:
        assert session.get(db.Setting, 'marker:' + owner)
        assert session.get(DailyPnlRow, (owner, 'USD', DAY)).closing_total == Decimal('1004.20')
        assert session.get(DailyPnlRow, (owner, 'USD', second)) is None
        assert session.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', second.isoformat())) is None
    assert check_day(client)['ok']


def test_backfill_preserves_explicit_null_and_rejects_destructive_patches(portfolio):
    owner, client = portfolio
    doc = daily_doc()
    doc.update(net_pnl=None, status='partial', cash_conflict=True)
    with db.Session.begin() as session:
        pnl_calendar.write_daily_pnl_backfill_shard(session, owner, [('USD', DAY, doc)])
    with db.Session() as session:
        assert session.get(DailyPnlRow, (owner, 'USD', DAY)).net_pnl is None
    assert check_day(client)['ok']
    for patch in [
        {'currency': 'USD', 'date': DAY.isoformat(), 'assets': [], 'status': 'final'},
        {**doc, 'assets': []},
        {**doc, 'assets': doc['assets'] * 2, 'total_count': 2},
        {**doc, 'assets': [{}]},
        {**doc, 'owner_id': str(uuid4())},
        {**doc, 'assets': [{**doc['assets'][0], 'asset_key': 'x' * 161}]},
        {**doc, 'currency': 'CNY'},
    ]:
        with db.Session.begin() as session:
            with pytest.raises(ValueError):
                pnl_calendar.write_daily_pnl_backfill_shard(session, owner, [('USD', DAY, patch)])
    assert check_day(client)['ok']


def test_shard_rejects_wrong_owner_and_duplicate_keys(portfolio):
    owner, client = portfolio
    item = ('USD', DAY, daily_doc())
    with db.Session.begin() as session:
        with pytest.raises(ValueError):
            pnl_calendar.write_daily_pnl_backfill_shard(session, owner, [item, item])
        token = db.request_owner.set(str(uuid4()))
        try:
            with pytest.raises(ValueError):
                pnl_calendar.write_daily_pnl_backfill_shard(session, owner, [item])
        finally:
            db.request_owner.reset(token)
    assert check_day(client)['ok']


def test_pre_net_pnl_payload_keeps_price_profit_separate(portfolio):
    from app import daily_pnl_repo

    owner, client = portfolio
    legacy = daily_doc()
    del legacy['net_pnl']
    legacy['pnl'] = '13'
    key = pnl_calendar.day_setting_key(owner, 'USD', DAY.isoformat())
    with db.Session.begin() as session:
        session.get(db.Setting, key).value = legacy
        assert v3_relational.sync_daily_pnl_v3(session, owner, 'USD', DAY, legacy)
    with db.Session() as session:
        doc = daily_pnl_repo.load_daily_pnl_range_v3(session, owner, 'USD', DAY, DAY)[DAY.isoformat()]
        assert doc.get('net_pnl') is None and Decimal(doc['pnl']) == Decimal('13')
    assert check_day(client)['ok']
