"""Regression tests for synchronous upload parse + opt-in auto-commit, canonical asset_key,
readable audit labels (`profile_bind`), and `/api/system/v3-sync`.
"""
from __future__ import annotations

import csv
import io
import os
from pathlib import Path
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app import import_jobs as ij
from app import main as app_main
from app import system_status as sys_st
from app import trades_unified as tu
from app.domain import FIELDS
from app.position_events import load_position_actions


def _csv_bytes(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, FIELDS, extrasaction='ignore')
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode('utf-8')


def test_sync_parse_and_auto_commit_csv_single_request(tmp_path: Path):
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_sync_' + uuid.uuid4().hex[:10]
    with eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    isolated = eng.execution_options(schema_translate_map={None: schema})
    app_db.Base.metadata.create_all(isolated)
    app_db.Session.configure(bind=isolated)
    try:
        owner = 'owner_sync_csv'
        tok = app_db.request_owner.set(owner)
        try:
            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                patch.object(ij, 'PRIVATE', tmp_path),
            ):
                # 1. sync_parse=true, auto_commit=true -> parses & commits in ONE request (no worker!)
                rows = [
                    {
                        'source_id': 'sync-dep-1', 'occurred_at': '2026-10-06T09:00:00+08:00',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    },
                    {
                        'source_id': 'sync-buy-1', 'occurred_at': '2026-10-06T10:00:00+08:00',
                        'kind': 'BUY', 'symbol': 'AAPL', 'currency': 'USD',
                        'quantity': '0.5', 'price': '100', 'fee': '1', 'fee_currency': 'USD',
                    },
                ]
                with TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
                    with patch('app.local_mode.resolve_local_owner', return_value=owner):
                        r = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'ledger',
                                'timezone_offset': '+08:00',
                                'timezone_confirmed': 'true',
                            },
                            files={'file': ('sync.csv', _csv_bytes(rows), 'text/csv')},
                        )
                        assert r.status_code == 200, r.text
                        body = r.json()
                        assert body['status'] == 'committed'
                        assert body['auto_committed'] is True
                        assert body['commit_mode'] == 'ledger'
                        assert body['commit_result']['new_count'] == 2

                        # Re-uploading same file is idempotent
                        r2 = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'ledger',
                            },
                            files={'file': ('sync.csv', _csv_bytes(rows), 'text/csv')},
                        )
                        assert r2.status_code == 200
                        assert r2.json()['status'] == 'committed'
                        assert r2.json()['auto_committed'] is False

                        # 2. record_only auto_commit writes canonical 4-part asset_key (`stock:US:USD:NVDA`)
                        buy_only = [{
                            'source_id': 'ro-buy-nvda', 'occurred_at': '2026-10-07T21:30:00+08:00',
                            'kind': 'BUY', 'symbol': 'NVDA', 'currency': 'USD',
                            'quantity': '1', 'price': '120', 'fee': '0.5', 'fee_currency': 'USD',
                        }]
                        r3 = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'record_only',
                                'timezone_offset': '+08:00',
                                'timezone_confirmed': 'true',
                            },
                            files={'file': ('ro.csv', _csv_bytes(buy_only), 'text/csv')},
                        )
                        assert r3.status_code == 200, r3.text
                        b3 = r3.json()
                        assert b3['status'] == 'committed'
                        assert b3['auto_committed'] is True
                        assert b3['commit_mode'] == 'record_only'

                        with app_db.Session() as s:
                            acts = load_position_actions(s, owner)
                            assert len(acts) == 1
                            assert acts[0]['asset_key'] == 'stock:US:USD:NVDA'
                            unified = tu.collect_unified_trades(s, owner)
                            keys_by_sym = {u['symbol']: u['asset_key'] for u in unified}
                            assert keys_by_sym['NVDA'] == 'stock:US:USD:NVDA'
                            assert keys_by_sym['AAPL'] == 'stock:US:USD:AAPL'

                        # 3. auto_commit=true gracefully falls back to `review` (not 500!) when gate fails
                        bad_ro = [{
                            'source_id': 'ro-dep-fail', 'occurred_at': '2026-10-08T10:00:00+08:00',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '50', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                        }]
                        r4 = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'record_only',
                            },
                            files={'file': ('dep.csv', _csv_bytes(bad_ro), 'text/csv')},
                        )
                        assert r4.status_code == 200, r4.text
                        b4 = r4.json()
                        assert b4['status'] == 'review'
                        assert b4['auto_committed'] is False
                        assert '仅支持 BUY/SELL' in (b4.get('auto_commit_skipped_reason') or '')
        finally:
            app_db.request_owner.reset(tok)
    finally:
        app_db.Session.configure(bind=app_db.engine)
        with eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        eng.dispose()


def test_audit_profile_bind_label_and_v3_sync_endpoint(tmp_path: Path):
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_auditv3_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        owner = 'owner_audit_v3'
        with TestSession.begin() as s:
            prof = app_db.ResearchProfile(
                id='prof-uuid-1',
                owner_id=owner,
                display_name='亚马逊',
                asset_type='stock',
                market='US',
                currency='USD',
                raw_symbol='AMZN',
                canonical_code='AMZN',
            )
            s.add(prof)
            s.add(app_db.Audit(owner_id=owner, action='profile_bind', target='prof-uuid-1'))
            s.add(app_db.Setting(key=f'portfolio_cash:{owner}', value={'USD': '25.5'}))
        tok = app_db.request_owner.set(owner)
        try:
            with TestSession() as s:
                snap = sys_st.build_system_status(s, owner)
                aud = snap['audit'][0]
                assert aud['action'] == 'profile_bind'
                assert aud['action_label'] == '资产档案绑定'
                assert aud['target_label'] == 'AMZN · 亚马逊'

            with (
                patch.object(app_main, 'Session', TestSession),
                patch.object(app_main, 'PRIVATE', tmp_path),
            ):
                with TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
                    with patch('app.local_mode.resolve_local_owner', return_value=owner):
                        resp = client.post('/api/system/v3-sync')
                        assert resp.status_code == 200, resp.text
                        data = resp.json()
                        assert data['ok'] is True
                        assert data['parity']['ok'] is True
                        assert data['synced']['cash_balances'] == 1
        finally:
            app_db.request_owner.reset(tok)
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()


def test_sync_parse_moomoo_auto_commit_and_tz_gate(tmp_path: Path):
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_sync_mm_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    fake_moomoo_payload = {
        'rows': [{
            'source_id': 'mm-sync-test-1',
            'occurred_at': '2026-10-06T21:30:11+08:00',
            'kind': 'BUY',
            'symbol': 'AMZN',
            'currency': 'USD',
            'quantity': '0.0791',
            'price': '252.65',
            'fee': '0.44',
            'fee_currency': 'USD',
            'evidence': {'market': 'US', 'raw_local_dt': '2026-10-06T21:30:11'},
        }],
        'notes': ['识别为 moomoo 英文月结单 PDF'],
        'issues': [],
        'reconciliation_issues': [],
        'reconciled': True,
        'requires_timezone_confirm': True,
        'timezone_confirmed': False,
        'timezone_offset': '+08:00',
        'statement_summary': {'parser': 'moomoo_english_pdf', 'reconciled': True, 'trade_count': 1},
    }
    def _minimal_pdf_bytes() -> bytes:
        objs = [
            b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n',
            b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n',
            b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n',
        ]
        buf = bytearray(b'%PDF-1.4\n')
        offsets = [0]
        for obj in objs:
            offsets.append(len(buf))
            buf.extend(obj)
        xref_pos = len(buf)
        buf.extend(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
        for off in offsets[1:]:
            buf.extend(f'{off:010d} 00000 n \n'.encode('ascii'))
        buf.extend(f'trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii'))
        return bytes(buf)

    valid_pdf_bytes = _minimal_pdf_bytes()
    try:
        owner = 'owner_mm_sync'
        tok = app_db.request_owner.set(owner)
        try:
            with (
                patch.object(app_main, 'Session', TestSession),
                patch.object(ij, 'Session', TestSession),
                patch.object(app_main, 'PRIVATE', tmp_path),
                patch.object(ij, 'PRIVATE', tmp_path),
                patch.object(ij, 'parse_file', return_value=fake_moomoo_payload),
            ):
                with TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
                    with patch('app.local_mode.resolve_local_owner', return_value=owner):
                        # 1. Without timezone_confirmed=true -> stops cleanly in review (never silent commit!)
                        r1 = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'auto',
                            },
                            files={'file': ('mm1.pdf', valid_pdf_bytes, 'application/pdf')},
                        )
                        assert r1.status_code == 200, r1.text
                        b1 = r1.json()
                        assert b1['status'] == 'review'
                        assert b1['auto_committed'] is False
                        assert '时区' in (b1.get('auto_commit_skipped_reason') or '')

                        # 2. Re-uploading same file WITH explicit manual_override + timezone_confirmed=true -> auto-commits into record_only!
                        r2 = client.post(
                            '/api/import-source',
                            data={
                                'platform': 'moomoo',
                                'currency': 'USD',
                                'sync_parse': 'true',
                                'auto_commit': 'true',
                                'commit_mode': 'auto',
                                'timezone_mode': 'manual_override',
                                'timezone_offset': '+08:00',
                                'timezone_confirmed': 'true',
                            },
                            files={'file': ('mm1.pdf', valid_pdf_bytes, 'application/pdf')},
                        )
                        assert r2.status_code == 200, r2.text
                        b2 = r2.json()
                        assert b2['status'] == 'committed'
                        assert b2['auto_committed'] is True
                        assert b2['commit_mode'] == 'record_only'
                        with TestSession() as s:
                            acts = load_position_actions(s, owner)
                            assert len(acts) == 1
                            assert acts[0]['asset_key'] == 'stock:US:USD:AMZN'
        finally:
            app_db.request_owner.reset(tok)
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()
