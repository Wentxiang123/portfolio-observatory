"""B2 regression tests: unified trades `batch_id` filtering & CSV export traceability (isolated PG)."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app import main as app_main
from app.position_events import save_position_actions


def test_unified_trades_batch_id_filter_and_owner_isolation():
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_b2_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        owner_a = 'b2_owner_a'
        owner_b = 'b2_owner_b'
        t0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acc_a', owner_id=owner_a, name='MM', platform='moomoo', currency='USD'))
            s.add(app_db.Batch(id='batch_l1', owner_id=owner_a, account_id='acc_a', filename='l1.csv', sha256='hl1', storage_key='l1.csv', status='committed'))
            s.add(app_db.Batch(id='batch_l2', owner_id=owner_a, account_id='acc_a', filename='l2.csv', sha256='hl2', storage_key='l2.csv', status='retracted'))
            s.add(app_db.Account(id='acc_b', owner_id=owner_b, name='MM', platform='moomoo', currency='USD'))
            s.add(app_db.Batch(id='batch_l1_b', owner_id=owner_b, account_id='acc_b', filename='b.csv', sha256='hlb', storage_key='b.csv', status='committed'))
            s.flush()
            s.add(app_db.Event(
                id='ev_a1', owner_id=owner_a, account_id='acc_a', batch_id='batch_l1',
                source_id='s1', occurred_at=t0, kind='BUY', symbol='AAPL', currency='USD',
                quantity=2, price=200, fee=1, fee_currency='USD', active=1,
            ))
            s.add(app_db.Event(
                id='ev_a2', owner_id=owner_a, account_id='acc_a', batch_id='batch_l2',
                source_id='s2', occurred_at=t0, kind='BUY', symbol='MSFT', currency='USD',
                quantity=1, price=400, fee=1, fee_currency='USD', active=0,
            ))
            s.add(app_db.Event(
                id='ev_b1', owner_id=owner_b, account_id='acc_b', batch_id='batch_l1_b',
                source_id='sb', occurred_at=t0, kind='BUY', symbol='NVDA', currency='USD',
                quantity=1, price=120, fee=1, fee_currency='USD', active=1,
            ))
            save_position_actions(s, owner_a, [
                {
                    'id': 'act_ro_1',
                    'source_batch_id': 'batch_ro_1',
                    'source_filename': 'mm.pdf',
                    'record_only': True,
                    'reverted': True,
                    'action_type': 'buy_external',
                    'symbol': 'TSLA',
                    'currency': 'USD',
                    'quantity': '1',
                    'price': '250',
                    'amount': '250',
                    'fee': '1',
                    'fee_currency': 'USD',
                    'occurred_at': '2026-12-10T16:00:00+08:00',
                },
            ])

        tok = app_db.request_owner.set(owner_a)
        try:
            with (
                patch.object(app_main, 'Session', TestSession),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner_a),
            ):
                # 1. Exact ledger batch filter
                r1 = client.get('/api/trades/unified?batch_id=batch_l1')
                assert r1.status_code == 200, r1.text
                items1 = r1.json()['items']
                assert [x['symbol'] for x in items1] == ['AAPL']
                assert items1[0]['batch_id'] == 'batch_l1'

                # 2. Retracted record_only batch filter
                r2 = client.get('/api/trades/unified?batch_id=batch_ro_1')
                assert r2.status_code == 200
                items2 = r2.json()['items']
                assert [x['symbol'] for x in items2] == ['TSLA']
                assert items2[0]['is_reverted'] is True
                assert items2[0]['is_record_only'] is True

                # 3. Cross-owner batch_id returns empty (zero leak!)
                r3 = client.get('/api/trades/unified?batch_id=batch_l1_b')
                assert r3.status_code == 200
                assert r3.json()['items'] == []

                # 4. CSV export respects batch_id filter
                r_csv = client.get('/api/trades/unified/export.csv?batch_id=batch_l2')
                assert r_csv.status_code == 200
                assert 'MSFT' in r_csv.text
                assert 'AAPL' not in r_csv.text
                assert 'TSLA' not in r_csv.text
        finally:
            app_db.request_owner.reset(tok)
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()
