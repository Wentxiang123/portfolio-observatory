"""Synthetic daily-close records for the H3 API and local tool contract."""
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
from app import db, main, pnl_calendar

PARAMS = {'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD'}
BASE = '/api/analytics/'


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def seed_month(owner):
    # Explicit month-opening balance, flat SGOV price, tax booked a day after dividend.
    total = Decimal('1000')
    with db.Session.begin() as session:
        session.add(db.Setting(key='ledger:' + owner, value={'n': 7}))
        for index in range(30):
            day = date(2026, 11, 1) + timedelta(days=index)
            net = Decimal({3: '-1', 15: '4.20', 16: '-0.63'}.get(day.day, '0'))
            doc = {
                'schema': 3, 'currency': 'USD', 'date': day.isoformat(),
                'timezone': 'Asia/Shanghai', 'status': 'final',
                'calculation_version': 2, 'ledger_version': 7,
                'is_estimated': False, 'is_provisional': False, 'missing_count': 0,
                'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': str(total), 'closing_total': str(total + net),
                'net_flow': '0', 'net_pnl': str(net), 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {
                    'trade_fees': '1' if day.day == 3 else '0',
                    'dividends': '4.20' if day.day == 15 else '0',
                    'standalone_fees': '0.63' if day.day == 16 else '0',
                    'withholding_tax': '0.63' if day.day == 16 else '0',
                    'opening_cash': '0',
                },
            }
            key = pnl_calendar.day_setting_key(owner, 'USD', day.isoformat())
            session.add(db.Setting(key=key, value=doc))
            total += net


def get_result(kind, **overrides):
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    return client.get(BASE + kind, params={**PARAMS, **overrides})


def test_month_and_snapshot_isolation(owner, monkeypatch):
    seed_month(owner)
    coverage = get_result('coverage').json()
    assert coverage['status'] == 'complete'
    assert coverage['coverage']['covered_days'] == 30
    snapshot = coverage['snapshot_id']
    result = get_result('attribution', snapshot_id=snapshot).json()
    assert result['snapshot_id'] == snapshot
    assert result['evidence_refs']
    assert result['quality']['reconciled']
    from app.analytics.tools import invoke_local_tool

    token = db.request_owner.set(owner)
    try:
        args = {**PARAMS, 'snapshot_id': snapshot}
        assert invoke_local_tool('get_coverage', args) == coverage
        assert invoke_local_tool('get_attribution', args) == result
        with pytest.raises(ValueError):
            invoke_local_tool('get_coverage', {**args, 'owner': 'other'})
        with pytest.raises(ValueError):
            invoke_local_tool('refresh', args)
    finally:
        db.request_owner.reset(token)
    for key, expected in [('opening', '1000'), ('closing', '1002.57'), ('net_flow', '0'), ('net_pnl', '2.57')]:
        assert isinstance(result['data'][key], str)
        assert Decimal(result['data'][key]) == Decimal(expected)
    monkeypatch.setenv('LOCAL_OWNER', str(uuid4()))
    assert get_result('attribution', snapshot_id=snapshot).status_code == 404
    assert get_result('coverage').json()['coverage']['covered_days'] == 0


def test_empty_read_does_not_write_or_fetch(owner, monkeypatch):
    connect = socket.socket.connect

    def local_only(sock, address):
        # Windows asyncio builds its event-loop wakeup socket pair over loopback.
        if address[0] in ('127.0.0.1', '::1'):
            return connect(sock, address)
        pytest.fail('Analytics attempted an outbound request')

    def inspect_statement(conn, cursor, statement, parameters, context, many):
        assert statement.strip().split()[0].upper() in {'SELECT', 'SHOW', 'SET', 'BEGIN'}

    monkeypatch.setattr(socket.socket, 'connect', local_only)
    event.listen(db.engine, 'before_cursor_execute', inspect_statement)
    try:
        result = get_result('attribution').json()
        assert result['status'] == 'unavailable'
        assert result['data']['net_pnl'] is None
    finally:
        event.remove(db.engine, 'before_cursor_execute', inspect_statement)


@pytest.mark.parametrize('params', [
    {'owner': 'other'}, {'account': 'other'}, {'url': 'https://example.org'},
    {'from': '2026-12-01'}, {'from': '2000-01-01'}, {'currency': 'USD:other'},
])
def test_reject_scope_expansion(owner, params):
    assert get_result('coverage', **params).status_code == 422


def test_concurrent_revision_change(owner):
    seed_month(owner)
    changed = False

    def change_after_first_read(conn, cursor, statement, parameters, context, many):
        nonlocal changed
        if changed or 'FROM settings' not in statement:
            return
        changed = True
        assert conn.exec_driver_sql('SHOW transaction_read_only').scalar_one() == 'on'
        assert conn.exec_driver_sql('SHOW transaction_isolation').scalar_one() == 'repeatable read'
        with db.Session.begin() as writer:
            writer.get(db.Setting, 'ledger:' + owner).value = {'n': 8}
            writer.delete(writer.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-15')))

    event.listen(db.engine, 'after_cursor_execute', change_after_first_read)
    try:
        initial = get_result('attribution').json()
    finally:
        event.remove(db.engine, 'after_cursor_execute', change_after_first_read)
    assert changed
    assert Decimal(initial['data']['net_pnl']) == Decimal('2.57')
    frozen = get_result('attribution', snapshot_id=initial['snapshot_id']).json()
    assert frozen['data'] == initial['data']
    fresh = get_result('attribution').json()
    assert fresh['status'] != 'complete'
    assert fresh['data']['net_pnl'] is None


def test_snapshot_expiry_and_scope(owner, monkeypatch):
    from app.analytics import snapshot

    seed_month(owner)
    sid = get_result('coverage').json()['snapshot_id']
    assert get_result('attribution', snapshot_id=sid, currency='CNY').status_code == 409
    assert get_result('coverage', snapshot_id=sid, to='2026-11-15').status_code == 409
    later = snapshot.monotonic() + snapshot.SNAPSHOT_TTL_SECONDS + 1
    monkeypatch.setattr(snapshot, 'monotonic', lambda: later)
    assert get_result('attribution', snapshot_id=sid).status_code == 409


@pytest.mark.parametrize('invalid', [
    {'net_pnl': None, 'status': 'partial', 'cash_conflict': True},
    {'ledger_version': 6}, {'calculation_version': 1}, {'calculation_version': 3},
    {'opening_total': None},
])
def test_missing_and_stale_days(owner, invalid):
    seed_month(owner)
    with db.Session.begin() as session:
        row = session.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-16'))
        row.value = {**row.value, **invalid}
    result = get_result('attribution').json()
    assert result['status'] != 'complete'
    assert result['data']['net_pnl'] is None


def test_manual_revision_is_owner_scoped_and_frozen(owner):
    seed_month(owner)
    initial = get_result('coverage').json()
    assert initial['calculation_version'] == 2

    def add_manual(identity):
        row_id = str(uuid4())
        with db.Session.begin() as session:
            session.add(db.ManualSnapshot(
                id=row_id, owner_id=identity, account_id='synthetic', symbol='H3PRIVATE',
                value=Decimal('123.45'), profit_kind='holding', asset_type='stock',
                market='US', market_symbol='H3PRIVATE', note='private test note',
                archived=False, as_of=datetime(2026, 11, 1, tzinfo=timezone.utc),
            ))
        return row_id

    add_manual(str(uuid4()))
    assert get_result('coverage').json()['manual_revision'] == initial['manual_revision']
    row_id = add_manual(owner)
    active = get_result('coverage').json()
    assert active['manual_revision'] and active['manual_revision'] != initial['manual_revision']
    assert 'H3PRIVATE' not in str(active) and 'private test note' not in str(active)
    with db.Session.begin() as session:
        session.get(db.ManualSnapshot, row_id).value = Decimal('123.46')
    changed = get_result('attribution').json()
    assert changed['manual_revision'] != active['manual_revision']
    frozen = get_result('attribution', snapshot_id=active['snapshot_id']).json()
    assert frozen['manual_revision'] == active['manual_revision']
    with db.Session.begin() as session:
        session.get(db.ManualSnapshot, row_id).archived = True
    assert get_result('coverage').json()['manual_revision'] != changed['manual_revision']
    with db.Session.begin() as session:
        session.delete(session.get(db.ManualSnapshot, row_id))
    assert get_result('coverage').json()['manual_revision'] == initial['manual_revision']


def test_live_version_is_independent_and_frozen(owner, monkeypatch):
    from app import live_quote_engine

    day = datetime.now(pnl_calendar.BJ_TZ).date()
    scope = {'from': day.isoformat(), 'to': day.isoformat()}
    bundle = {'generation': 8, 'curve_version': 2, 'seq': 123,
              'doc': {'net_pnl': '777.88'}, 'assets_doc': {'private': 'never expose'}}
    reads = []

    def read_bundle(identity, iso_day):
        reads.append((identity, iso_day))
        return bundle

    monkeypatch.setattr(live_quote_engine, 'get_memory_live_bundle', read_bundle)
    yesterday = (day - timedelta(days=1)).isoformat()
    prior = get_result('coverage', **{'from': yesterday, 'to': yesterday}).json()
    assert prior['live_version'] is None and not reads
    coverage = get_result('coverage', **scope).json()
    assert coverage['live_version'] == {'day': day.isoformat(), 'generation': 8,
                                        'curve_version': 2, 'seq': 123}
    bundle.update(generation=9, curve_version=3, seq=1)
    frozen = get_result('attribution', **scope, snapshot_id=coverage['snapshot_id']).json()
    assert frozen['live_version'] == coverage['live_version']
    assert reads == [(owner, day.isoformat())]
    assert frozen['data']['net_pnl'] is None
    assert '777.88' not in str(frozen) and 'never expose' not in str(frozen)
    assert get_result('coverage', **scope).json()['live_version']['generation'] == 9
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: day + timedelta(days=1))
    assert get_result('coverage', **scope).json()['live_version'] is None
    replay = get_result('coverage', **scope, snapshot_id=coverage['snapshot_id']).json()
    assert replay['live_version'] == coverage['live_version']
    assert len(reads) == 2


def test_frozen_projection_cannot_be_mutated(owner):
    from app.analytics.snapshot import get_frozen_snapshot

    seed_month(owner)
    with db.Session.begin() as session:
        row = session.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-01'))
        row.value = {**row.value, 'assets': [{'symbol': 'PRIVATE'}], 'timeline': [123]}
    sid = get_result('coverage').json()['snapshot_id']
    snap = get_frozen_snapshot(owner, sid, date_from=date(2026, 11, 1),
                               date_to=date(2026, 11, 30), currency='USD')
    doc = snap.days[0][1]
    assert 'timeline' not in doc and 'assets' not in doc
    with pytest.raises(TypeError):
        doc['net_pnl'] = '999'
    with pytest.raises(TypeError):
        doc['ledger_components']['dividends'] = '999'
    result = get_result('attribution', snapshot_id=sid).json()
    assert Decimal(result['data']['dividends']) == Decimal('4.20')
    assert Decimal(result['data']['withholding_tax']) == Decimal('0.63')


def test_lock_timeout_rolls_back_and_can_retry(owner):
    seed_month(owner)
    # Release the lock even if a regression disables the database timeout.
    with ThreadPoolExecutor(max_workers=1) as pool, db.engine.begin() as blocker:
        blocker.exec_driver_sql('LOCK TABLE manual_snapshots IN ACCESS EXCLUSIVE MODE')
        response = pool.submit(get_result, 'coverage').result(timeout=10)
        assert response.status_code == 504
        assert 'manual_snapshots' not in response.text and owner not in response.text
    assert get_result('coverage').json()['status'] == 'complete'


def test_duplicate_query_and_blank_snapshot_are_rejected(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    for key, value in [('currency', 'CNY'), ('from', '2026-11-02')]:
        params = [*PARAMS.items(), (key, value)]
        assert client.get(BASE + 'coverage', params=params).status_code == 422
    assert get_result('attribution', snapshot_id='').status_code == 422


def test_statement_timeout_and_recovery(owner):
    def delay_first_read(conn, cursor, statement, parameters, context, many):
        if 'FROM settings' not in statement:
            return
        assert conn.exec_driver_sql('SHOW statement_timeout').scalar_one() != '0'
        conn.exec_driver_sql("SET LOCAL statement_timeout = '30ms'")
        conn.exec_driver_sql('SELECT pg_sleep(0.2)')

    event.listen(db.engine, 'before_cursor_execute', delay_first_read)
    try:
        assert get_result('coverage').status_code == 504
    finally:
        event.remove(db.engine, 'before_cursor_execute', delay_first_read)
    assert get_result('coverage').status_code == 200


@pytest.mark.parametrize('identity', [None, '', '__no_owner__', '__anonymous__'])
def test_tool_requires_active_identity(identity):
    from app.analytics.tools import invoke_local_tool

    token = db.request_owner.set(identity)
    try:
        with pytest.raises(HTTPException) as error:
            invoke_local_tool('get_coverage', PARAMS)
        assert error.value.status_code == 403
    finally:
        db.request_owner.reset(token)
