"""B3 Read-Only Query Boundary, Independent v3 Trades Reader, Shadow Comparison & Fault Injection Tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session as SqlSession

API_DIR = Path(__file__).resolve().parents[1] / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import fx as fx_mod  # noqa: E402
from app import main as app_main  # noqa: E402
from app import position_events as pe  # noqa: E402
from app import v3_read_shadow as b3  # noqa: E402
from app import v3_relational as v3r  # noqa: E402
from app.db import Account, Batch, Event, Session, Setting, request_owner  # noqa: E402
from app.v3_models import TransactionLegRow, TransactionRow  # noqa: E402


@pytest.fixture(autouse=True)
def _ensure_b3_schema():
    app_db.Base.metadata.create_all(app_db.engine)


def test_readonly_ledger_and_fx_zero_writes_zero_network(monkeypatch):
    """Inside PostgreSQL REPEATABLE READ READ ONLY with network blocked,
    get_ledger_version_readonly, get_fx_rates_readonly, and portfolio_snapshot
    MUST NOT execute any INSERT/UPDATE or external HTTP call.
    """
    owner = 'b3_ro_empty_owner'
    tok = request_owner.set(owner)
    try:
        def _forbid_network(*_a, **_kw):
            raise AssertionError('只读查询禁止触发外部汇率网络请求')

        monkeypatch.setattr(fx_mod, 'fetch_live_fx_snapshot', _forbid_network)

        with app_db.engine.connect() as conn:
            conn = conn.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
            with conn.begin():
                ro = conn.execute(text('SHOW transaction_read_only')).scalar()
                assert str(ro).lower() == 'on'
                with SqlSession(bind=conn) as s:
                    assert app_main.get_ledger_version_readonly(s) is None
                    fx_res = fx_mod.get_fx_rates_readonly(s)
                    assert fx_res.get('read_only') is True
                    assert fx_res.get('rates') == {} or isinstance(fx_res.get('rates'), dict)
                    snap = app_main.portfolio_snapshot(s)
                    assert snap['ledger_version'] == 0
    finally:
        request_owner.reset(tok)


def test_b3_trades_shadow_parity_fault_injection_and_switch_rollback(monkeypatch):
    """Verify independent v3 trades reader matches legacy across ledger, pos_actions, record_only,
    reverted rows, and standalone DCA; detects injected v3 amount tampering; and supports
    legacy -> shadow -> v3 -> legacy switching with persistent observation ledger & audit log.
    """
    owner = 'b3_shadow_test_owner'
    tok = request_owner.set(owner)
    try:
        with Session.begin() as s:
            acct = Account(id='b3_acct_1', owner_id=owner, name='IBKR USD', platform='ibkr', currency='USD')
            batch = Batch(
                id='b3_batch_1',
                owner_id=owner,
                account_id=acct.id,
                filename='ibkr_sample.csv',
                sha256='b3sha1',
                storage_key='b3_sample.csv',
                status='done',
                version=1,
                payload={},
            )
            other_batch = Batch(
                id='b3_batch_2', owner_id=owner, account_id=acct.id, filename='second.csv',
                sha256='b3sha2', storage_key='b3_second.csv', status='done', version=1, payload={},
            )
            s.add_all([acct, batch, other_batch])
            s.flush()

            ev_active = Event(
                id='b3_ev_1',
                owner_id=owner,
                account_id=acct.id,
                batch_id=batch.id,
                source_id='ext-buy-1',
                occurred_at=datetime(2026, 12, 18, 14, 30, 0, tzinfo=timezone.utc),
                kind='BUY',
                symbol='AAPL',
                currency='USD',
                quantity=Decimal('2'),
                price=Decimal('200'),
                fee=Decimal('1'),
                fee_currency='USD',
                active=1,
                evidence={},
            )
            ev_rev = Event(
                id='b3_ev_2',
                owner_id=owner,
                account_id=acct.id,
                batch_id=other_batch.id,
                source_id='ext-buy-2',
                occurred_at=datetime(2026, 12, 19, 14, 30, 0, tzinfo=timezone.utc),
                kind='BUY',
                symbol='AAPL',
                currency='USD',
                quantity=Decimal('1'),
                price=Decimal('400'),
                fee=Decimal('0.5'),
                fee_currency='USD',
                active=0,
                evidence={},
            )
            s.add_all([ev_active, ev_rev])
            s.flush()

            pe.save_position_actions(s, owner, [
                {
                    'id': 'b3_pa_1',
                    'action_type': 'buy_external',
                    'symbol': 'SGOV',
                    'currency': 'USD',
                    'quantity': '1.5',
                    'price': '100',
                    'amount': '150',
                    'fee': '0.15',
                    'fee_currency': 'USD',
                    'occurred_at': '2026-12-20T15:00:00+08:00',
                    'platform': 'IBKR',
                    'record_only': True,
                    'reverted': False,
                    'source_batch_id': batch.id,
                    'external_ref': 'ro-sgov-1',
                },
            ])
            pe.save_dca_execs(s, owner, [
                {
                    'id': 'b3_dca_1',
                    'plan_id': 'b3_plan_1',
                    'symbol': '510300',
                    'currency': 'CNY',
                    'amount': '500',
                    'status': 'pending',
                    'scheduled_date': '2026-12-22',
                    'effective_date': '2026-12-22',
                },
            ])
            v3r.backfill_all_v3_tables(s, owner_filter=owner)

        # 1. Clean READ ONLY shadow comparison -> 0 diffs!
        clean_res = b3.run_readonly_trades_shadow_check(app_db.engine, owner)
        assert clean_res['read_only_verified'] is True
        assert clean_res['ok'] is True
        assert clean_res['diff_count'] == 0
        assert clean_res['total_legacy'] == 4
        assert clean_res['total_v3'] == 4

        # 2. Fault injection: tamper with v3 leg amount (+100) -> shadow check MUST catch it!
        with Session.begin() as s:
            tx = s.scalar(
                select(TransactionRow)
                .where(TransactionRow.owner_id == owner, TransactionRow.external_ref == 'ext-buy-1')
            )
            assert tx is not None
            leg = s.scalar(
                select(TransactionLegRow)
                .where(TransactionLegRow.transaction_id == tx.id, TransactionLegRow.leg_type == 'asset')
            )
            assert leg is not None
            orig_qty = leg.quantity
            leg.quantity = Decimal('3')  # tampered quantity!

        diff_res = b3.run_readonly_trades_shadow_check(app_db.engine, owner)
        assert diff_res['ok'] is False
        assert diff_res['status'] == 'diff'
        assert diff_res['diff_count'] > 0

        # Restore original value -> back to 0 diffs!
        with Session.begin() as s:
            tx = s.scalar(
                select(TransactionRow)
                .where(TransactionRow.owner_id == owner, TransactionRow.external_ref == 'ext-buy-1')
            )
            leg = s.scalar(
                select(TransactionLegRow)
                .where(TransactionLegRow.transaction_id == tx.id, TransactionLegRow.leg_type == 'asset')
            )
            leg.quantity = orig_qty

        assert b3.run_readonly_trades_shadow_check(app_db.engine, owner)['ok'] is True

        # A mismatched or missing key on the same symbol must not match the other batch.
        for bad_batch in ('b3_batch_2', None):
            with Session.begin() as s:
                tx = s.scalar(select(TransactionRow).where(TransactionRow.external_ref == 'ext-buy-1'))
                tx.source_batch_id = bad_batch
            assert not b3.run_readonly_trades_shadow_check(app_db.engine, owner)['ok']
        with Session.begin() as s:
            tx = s.scalar(select(TransactionRow).where(TransactionRow.external_ref == 'ext-buy-1'))
            tx.source_batch_id = batch.id

        # 3. HTTP endpoints: switch legacy -> shadow -> v3 -> legacy + audit log
        monkeypatch.setenv('LOCAL_OWNER', owner)
        app_main.app.dependency_overrides[app_main.require_active_owner] = lambda: owner
        try:
            client = TestClient(app_main.app, client=('127.0.0.1', 50000))
            r_sw1 = client.put('/api/system/b3-read-switch', json={'domain': 'trades', 'mode': 'shadow'})
            assert r_sw1.status_code == 200
            assert r_sw1.json()['switches']['trades'] == 'shadow'

            clock = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
            monkeypatch.setattr(b3, 'now', lambda: clock)
            cutover = {'domain': 'trades', 'mode': 'v3'}
            for _ in range(7):
                clock += timedelta(days=1)
                assert client.get('/api/trades/unified?currency=USD').status_code == 200
            assert client.put('/api/system/b3-read-switch', json=cutover).status_code in (409, 422)

            r_trades_shadow = client.get('/api/trades/unified')
            assert r_trades_shadow.status_code == 200
            assert r_trades_shadow.json()['total'] == 4

            r_chk = client.post('/api/system/b3-shadow-check')
            assert r_chk.status_code == 200
            assert r_chk.json()['ok'] is True
            dom_st = r_chk.json()['shadow_status']['domains']['trades']
            assert dom_st['total_checks'] >= 2
            assert dom_st['diff_count'] == 0
            assert dom_st['observed_days_count'] >= 1
            for _ in range(5):
                clock += timedelta(days=1)
                assert client.post('/api/system/b3-shadow-check').json()['ok']
            assert not client.post('/api/system/b3-shadow-check').json()['shadow_status']['domains']['trades']['ready_for_cutover']
            assert client.put('/api/system/b3-read-switch', json=cutover).status_code in (409, 422)
            clock += timedelta(days=1)
            ready = client.post('/api/system/b3-shadow-check').json()['shadow_status']['domains']
            assert ready['trades']['ready_for_cutover']
            assert ready['trades']['legacy_p95_ms'] is not None
            assert ready['trades']['v3_p95_ms'] is not None
            assert not ready['daily_pnl']['ready_for_cutover']

            # Cutover to v3 read & compare exact response + CSV export
            assert client.put('/api/system/b3-read-switch', json={'domain': 'trades', 'mode': 'v3'}).status_code == 200
            r_trades_v3 = client.get('/api/trades/unified')
            assert r_trades_v3.status_code == 200
            assert r_trades_v3.json()['total'] == 4
            assert r_trades_v3.json()['summary_by_currency'] == r_trades_shadow.json()['summary_by_currency']
            r_csv = client.get('/api/trades/unified/export.csv')
            assert r_csv.status_code == 200 and 'AAPL' in r_csv.text and 'SGOV' in r_csv.text

            # Instant rollback to legacy
            r_rb = client.put('/api/system/b3-read-switch', json={'domain': 'trades', 'mode': 'legacy'})
            assert r_rb.status_code == 200
            assert r_rb.json()['switches']['trades'] == 'legacy'
        finally:
            app_main.app.dependency_overrides.pop(app_main.require_active_owner, None)
    finally:
        request_owner.reset(tok)
