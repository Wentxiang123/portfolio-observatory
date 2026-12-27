"""A1 single-currency monthly review acceptance tests (strictly isolated PostgreSQL)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import socket
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, main, pnl_calendar
from app.analytics.tools import LOCAL_ANALYTICS_TOOLS

PARAMS = {'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD'}


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def _seed_sgov_month_with_ledger(owner: str, *, include_holding: bool = True) -> str:
    """Seed the canonical H2/A1 SGOV month: opening 1000, buy fee 1, dividend 4.20, tax 0.63 -> net_pnl 2.57."""
    batch_id = str(uuid4())
    acct_id = str(uuid4())
    total = Decimal('1000')
    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 7}))
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))
        s.add(
            db.Batch(
                id=batch_id,
                owner_id=owner,
                account_id=acct_id,
                filename='sgov_nov_2026.csv',
                sha256=uuid4().hex,
                storage_key='sgov_nov_2026.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        events = [
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='sgov-open-cash',
                occurred_at=datetime(2026, 11, 3, 1, 59, 59, tzinfo=timezone.utc),
                kind='OPENING',
                symbol='USD',
                currency='USD',
                quantity=Decimal('1000'),
                price=Decimal('1'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={'sub_kind': 'opening_cash'},
            ),
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='sgov-buy-1',
                occurred_at=datetime(2026, 11, 3, 2, 0, 0, tzinfo=timezone.utc),
                kind='BUY',
                symbol='SGOV',
                currency='USD',
                quantity=Decimal('5'),
                price=Decimal('100'),
                fee=Decimal('1'),
                fee_currency='USD',
                active=1,
                evidence={'intent_tag': 'cash_mgmt'},
            ),
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='sgov-div-1',
                occurred_at=datetime(2026, 11, 15, 2, 0, 0, tzinfo=timezone.utc),
                kind='DIVIDEND',
                symbol='USD',
                currency='USD',
                quantity=Decimal('4.20'),
                price=Decimal('1'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={'related_symbol': 'SGOV', 'sub_kind': 'dividend'},
            ),
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='sgov-tax-1',
                occurred_at=datetime(2026, 11, 16, 2, 0, 0, tzinfo=timezone.utc),
                kind='FEE',
                symbol='USD',
                currency='USD',
                quantity=Decimal('0.63'),
                price=Decimal('1'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={'related_symbol': 'SGOV', 'sub_kind': 'withholding_tax'},
            ),
        ]
        if not include_holding:
            events.append(
                db.Event(
                    id=str(uuid4()),
                    owner_id=owner,
                    account_id=acct_id,
                    batch_id=batch_id,
                    source_id='sgov-sell-all',
                    occurred_at=datetime(2026, 11, 28, 2, 0, 0, tzinfo=timezone.utc),
                    kind='SELL',
                    symbol='SGOV',
                    currency='USD',
                    quantity=Decimal('5'),
                    price=Decimal('100'),
                    fee=Decimal('0'),
                    fee_currency='USD',
                    active=1,
                    evidence={},
                )
            )
        for ev in events:
            s.add(ev)

        for idx in range(30):
            day = date(2026, 11, 1) + timedelta(days=idx)
            net = Decimal({3: '-1', 15: '4.20', 16: '-0.63'}.get(day.day, '0'))
            doc = {
                'schema': 3,
                'currency': 'USD',
                'date': day.isoformat(),
                'timezone': 'Asia/Shanghai',
                'status': 'final',
                'calculation_version': 2,
                'ledger_version': 7,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': str(total),
                'closing_total': str(total + net),
                'net_flow': '0',
                'net_pnl': str(net),
                'pnl': '0',
                'unattributed_pnl': '0',
                'ledger_components': {
                    'trade_fees': '1' if day.day == 3 else '0',
                    'dividends': '4.20' if day.day == 15 else '0',
                    'standalone_fees': '0.63' if day.day == 16 else '0',
                    'withholding_tax': '0.63' if day.day == 16 else '0',
                    'opening_cash': '0',
                },
                'assets': [
                    {'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'ok', 'pnl': '0'}
                ],
            }
            s.add(db.Setting(key=pnl_calendar.day_setting_key(owner, 'USD', day.isoformat()), value=doc))
            total += net
    return batch_id


def test_a1_sgov_drilldown_missing_price_and_revocation_flow(owner, monkeypatch):
    _seed_sgov_month_with_ledger(owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # Ensure strictly read-only SQL & zero outbound network across scopes/coverage/attribution/evidence
    connect = socket.socket.connect

    def local_only(sock, address):
        if address[0] in ('127.0.0.1', '::1'):
            return connect(sock, address)
        pytest.fail('A1 analytics attempted an outbound network call')

    def sql_readonly_guard(conn, cursor, statement, parameters, context, many):
        assert statement.strip().split()[0].upper() in {'SELECT', 'SHOW', 'SET', 'BEGIN'}

    monkeypatch.setattr(socket.socket, 'connect', local_only)
    event.listen(db.engine, 'before_cursor_execute', sql_readonly_guard)
    try:
        # 1. Scopes discovery
        scopes = client.get('/api/analytics/scopes').json()
        assert scopes['portfolio'] == 'all'
        assert scopes['default_currency'] == 'USD'
        assert scopes['default_month'] == '2026-11'
        assert scopes['has_historical_calendar'] is True
        assert scopes['has_current_holdings'] is True

        # 2. Coverage + attribution sharing frozen snapshot
        cov = client.get('/api/analytics/coverage', params=PARAMS).json()
        assert cov['status'] == 'complete'
        assert cov['coverage']['covered_days'] == 30
        assert cov['data']['missing_symbols'] == []
        sid = cov['snapshot_id']

        attr = client.get('/api/analytics/attribution', params={**PARAMS, 'snapshot_id': sid}).json()
        assert attr['snapshot_id'] == sid
        assert Decimal(attr['data']['opening']) == Decimal('1000')
        assert Decimal(attr['data']['closing']) == Decimal('1002.57')
        assert Decimal(attr['data']['net_flow']) == Decimal('0')
        assert Decimal(attr['data']['net_pnl']) == Decimal('2.57')
        assert Decimal(attr['data']['trade_fees']) == Decimal('1')
        assert Decimal(attr['data']['dividends']) == Decimal('4.20')
        assert Decimal(attr['data']['withholding_tax']) == Decimal('0.63')

        # 3. Click net_pnl 2.57 -> read-only evidence drill-down bound to same snapshot_id
        ev = client.get(
            '/api/analytics/evidence',
            params={**PARAMS, 'snapshot_id': sid, 'metric': 'net_pnl'},
        ).json()
        assert ev['snapshot_id'] == sid
        assert ev['data']['trade_summary']['fee_sum'] == '1'
        assert Decimal(ev['data']['trade_summary']['dividend_sum']) == Decimal('4.2')
        assert Decimal(ev['data']['trade_summary']['withholding_tax_sum']) == Decimal('0.63')
        source_ids = {t['source_id'] for t in ev['data']['trades']}
        assert {'sgov-buy-1', 'sgov-div-1', 'sgov-tax-1'} <= source_ids

        # Metric filter drill-down: withholding_tax returns only the tax row
        tax_ev = client.get(
            '/api/analytics/evidence',
            params={**PARAMS, 'snapshot_id': sid, 'metric': 'withholding_tax'},
        ).json()
        assert len(tax_ev['data']['trades']) == 1
        assert tax_ev['data']['trades'][0]['source_id'] == 'sgov-tax-1'
        assert tax_ev['data']['trades'][0]['related_symbol'] == 'SGOV'
    finally:
        event.remove(db.engine, 'before_cursor_execute', sql_readonly_guard)
        monkeypatch.setattr(socket.socket, 'connect', connect)

    # 4. Delete one day's price (mark day 15 missing valuation for SGOV) -> gap exposed, net_pnl becomes None!
    day15_key = pnl_calendar.day_setting_key(owner, 'USD', '2026-11-15')
    with db.Session.begin() as s:
        row15 = s.get(db.Setting, day15_key)
        saved_day15 = dict(row15.value)
        row15.value = {
            **saved_day15,
            'status': 'missing',
            'missing_count': 1,
            'net_pnl': None,
            'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'missing', 'error': '缺价'}],
        }

    cov_gap = client.get('/api/analytics/coverage', params=PARAMS).json()
    assert cov_gap['status'] == 'partial'
    assert cov_gap['coverage']['covered_days'] == 29
    assert cov_gap['data']['missing_dates'] == ['2026-11-15']
    assert cov_gap['data']['missing_symbols'] == ['SGOV']
    assert cov_gap['data']['gaps'][0]['missing_symbols'] == ['SGOV']
    attr_gap = client.get('/api/analytics/attribution', params={**PARAMS, 'snapshot_id': cov_gap['snapshot_id']}).json()
    assert attr_gap['data']['net_pnl'] is None

    # 5. Restore day 15, then retract batch (bump ledger_version to 8) -> refresh invalidates old summary!
    with db.Session.begin() as s:
        s.get(db.Setting, day15_key).value = saved_day15
        s.get(db.Setting, f'ledger:{owner}').value = {'n': 8}

    cov_revoked = client.get('/api/analytics/coverage', params=PARAMS).json()
    assert cov_revoked['status'] == 'partial'
    assert cov_revoked['quality']['stale'] is True
    assert cov_revoked['quality']['reconciled'] is False
    assert 'stale_revision' in cov_revoked['reason_codes']
    attr_revoked = client.get(
        '/api/analytics/attribution', params={**PARAMS, 'snapshot_id': cov_revoked['snapshot_id']}
    ).json()
    assert attr_revoked['data']['net_pnl'] is None
    assert attr_revoked['data']['dividends'] is None
    assert attr_revoked['data']['withholding_tax'] is None

    # Raw evidence & scope endpoints are NEVER registered as local analytics model tools
    assert {'get_coverage', 'get_attribution'} <= set(LOCAL_ANALYTICS_TOOLS.keys())
    assert 'get_evidence' not in LOCAL_ANALYTICS_TOOLS and 'get_scopes' not in LOCAL_ANALYTICS_TOOLS


def test_a1_liquidated_manual_only_and_current_value_only_scopes(owner, monkeypatch):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. Liquidated user (0 current holdings, valid historical calendar) -> still discovers 2026-11 USD!
    _seed_sgov_month_with_ledger(owner, include_holding=False)
    scopes_liq = client.get('/api/analytics/scopes').json()
    assert scopes_liq['has_current_holdings'] is False
    assert scopes_liq['has_historical_calendar'] is True
    assert scopes_liq['default_currency'] == 'USD'
    assert scopes_liq['default_month'] == '2026-11'
    assert client.get('/api/analytics/coverage', params=PARAMS).json()['status'] == 'complete'

    # 2. Manual-only user with current value ONLY (no historical calendar)
    owner_manual = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner_manual)
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner_manual, name='Alipay', platform='manual', currency='CNY'))
        s.add(
            db.ManualSnapshot(
                id=str(uuid4()),
                owner_id=owner_manual,
                account_id=acct_id,
                symbol='000001',
                value=Decimal('5000'),
                profit_kind='holding',
                asset_type='fund',
                market='FUND_CN',
                market_symbol='000001',
                note='manual only',
                archived=False,
                as_of=datetime(2026, 12, 20, tzinfo=timezone.utc),
            )
        )
    scopes_m = client.get('/api/analytics/scopes').json()
    assert scopes_m['has_current_holdings'] is True
    assert scopes_m['has_manual_snapshots'] is True
    assert scopes_m['has_ledger_events'] is False
    assert scopes_m['has_historical_calendar'] is False
    assert scopes_m['default_currency'] == 'CNY'

    cov_m = client.get(
        '/api/analytics/coverage',
        params={'from': '2026-12-01', 'to': '2026-12-31', 'currency': 'CNY'},
    ).json()
    assert cov_m['status'] == 'unavailable'

    # 3. Cross-owner isolation & strict validation on scopes/evidence
    assert client.get('/api/analytics/scopes', params={'owner': owner}).status_code == 422
    assert client.get('/api/analytics/evidence', params={**PARAMS, 'owner': owner}).status_code == 422
    assert client.get('/api/analytics/evidence', params={**PARAMS, 'date': '2026-12-01'}).status_code == 422
    # Snapshot belonging to original owner is 404 for owner_manual
    monkeypatch.setenv('LOCAL_OWNER', owner)
    orig_sid = client.get('/api/analytics/coverage', params=PARAMS).json()['snapshot_id']
    monkeypatch.setenv('LOCAL_OWNER', owner_manual)
    assert client.get('/api/analytics/evidence', params={**PARAMS, 'snapshot_id': orig_sid}).status_code == 404
