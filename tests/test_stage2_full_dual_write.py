"""Stage 2 Step 2 & 3 tests: full transactional dual-write across all v3.0 relational tables (isolated PG)."""
from __future__ import annotations

from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
import uuid

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import v3_models  # noqa: E402, F401
from app import v3_relational as v3r  # noqa: E402


def test_stage2_full_dual_write_keeps_parity_ok_across_all_domains(tmp_path: Path):
    import hashlib
    import json
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_s2f_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    owner = 'owner_s2_full'
    day = date(2026, 12, 20)
    t_now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)

    try:
        # 1. Insert ledger event, manual snapshot, cash, fund proxy, DCA plan/exec, pos_action, daily_pnl
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acc_s2', owner_id=owner, name='OKX', platform='OKX', currency='USDT'))
            s.add(app_db.Batch(id='b_s2', owner_id=owner, account_id='acc_s2', filename='a.csv', sha256='hs2', storage_key='a.csv', status='committed'))
            s.flush()
            ev = app_db.Event(
                id='ev_s2', owner_id=owner, account_id='acc_s2', batch_id='b_s2', source_id='s_s2',
                occurred_at=t_now, kind='BUY', symbol='SOL', currency='USDT',
                quantity=2, price=150, fee=0.3, fee_currency='USDT', active=1,
            )
            s.add(ev)
            s.flush()
            assert v3r.sync_ledger_event_v3(s, ev) is True

            ms = app_db.ManualSnapshot(
                owner_id=owner, account_id='acc_s2', id='ms_s2', symbol='BTC',
                value=10000, profit=500, cost=9500, quantity=0.1,
                profit_kind='holding', asset_type='crypto', market='CRYPTO', market_symbol='BTC-USDT',
                note='', archived=False, as_of=t_now,
            )
            s.add(ms)
            s.flush()
            assert v3r.sync_position_baseline_v3(s, ms, currency='USDT') is True

            cash_val = {'USDT': '2500.5', 'USD': '1000'}
            s.add(app_db.Setting(key=f'portfolio_cash:{owner}', value=cash_val))
            assert v3r.sync_cash_balance_v3(s, owner, 'USDT', '2500.5') is True
            assert v3r.sync_cash_balance_v3(s, owner, 'USD', '1000') is True

            proxy_cfg = {'proxy_symbol': '512890.SS', 'ratio': '0.95', 'label': '红利', 'enabled': True}
            s.add(app_db.Setting(key=f'fund_proxy:{owner}', value={'items': {'007466': proxy_cfg}}))
            assert v3r.sync_fund_proxy_v3(s, owner, '007466', proxy_cfg) is True

            plans = [{'id': 'dp1', 'symbol': '007466', 'currency': 'CNY', 'amount': '500', 'enabled': True}]
            s.add(app_db.Setting(key=f'dca_plans:{owner}', value={'items': plans}))
            assert v3r.sync_dca_plans_v3(s, owner, plans) is True

            execs = [{'id': 'de1', 'plan_id': 'dp1', 'action_id': 'pa1', 'symbol': '007466', 'currency': 'CNY', 'status': 'confirmed', 'amount': '500', 'confirmed_quantity': '300', 'confirmed_price': '1.66'}]
            s.add(app_db.Setting(key=f'dca_execs:{owner}', value={'items': execs}))
            assert v3r.sync_dca_execs_v3(s, owner, execs) is True

            acts = [{'id': 'pa1', 'account_id': 'acc_s2', 'action_type': 'buy_external', 'dca_plan_id': 'dp1', 'symbol': '007466', 'currency': 'CNY', 'quantity': '300', 'price': '1.66', 'amount': '500', 'fee': '0.5', 'fee_currency': 'CNY', 'occurred_at': '2026-12-20T15:00:00+08:00'}]
            s.add(app_db.Setting(key=f'pos_actions:{owner}', value={'items': acts}))
            assert v3r.sync_pos_actions_v3(s, owner, acts) is True

            pnl_doc = {
                'opening_total': '1000', 'closing_total': '1020', 'net_flow': '0', 'pnl': '20',
                'assets': [{'asset_key': 'crypto:CRYPTO:USDT:SOL', 'symbol': 'SOL', 'pnl': '20', 'close_val': '1020'}],
            }
            s.add(app_db.Setting(key=f'pnlcal:{owner}:USDT:{day.isoformat()}', value=pnl_doc))
            assert v3r.sync_daily_pnl_v3(s, owner, 'USDT', day, pnl_doc) is True

        with TestSession() as s:
            p1 = v3r.verify_v3_parity(s, owner_filter=owner, backups_dir=tmp_path / 'backups')
        assert p1['ok'] is True, f"p1 diffs={p1['diffs']} domains={p1['domains']}"

        # 2. Mutate & delete across domains -> parity MUST STAY ok=True with zero diffs!
        with TestSession.begin() as s:
            # Retract ledger event
            ev_db = s.get(app_db.Event, 'ev_s2')
            ev_db.active = 0
            v3r.sync_ledger_event_v3(s, ev_db)

            # Delete manual snapshot
            ms_db = s.get(app_db.ManualSnapshot, 'ms_s2')
            s.delete(ms_db)
            v3r.delete_position_baselines_v3(s, ['ms_s2'])

            # Remove USD cash
            s.get(app_db.Setting, f'portfolio_cash:{owner}').value = {'USDT': '2600'}
            v3r.sync_cash_balance_v3(s, owner, 'USDT', '2600')
            v3r.sync_cash_balance_v3(s, owner, 'USD', None)

            # Delete fund proxy
            s.get(app_db.Setting, f'fund_proxy:{owner}').value = {'items': {}}
            v3r.sync_fund_proxy_v3(s, owner, '007466', None)

            # Delete DCA plan
            s.get(app_db.Setting, f'dca_plans:{owner}').value = {'items': []}
            v3r.sync_dca_plans_v3(s, owner, [])

            # Update daily_pnl
            pnl_doc2 = {
                'opening_total': '1000', 'closing_total': '1045.5', 'net_flow': '0', 'pnl': '45.5',
                'assets': [{'asset_key': 'crypto:CRYPTO:USDT:SOL', 'symbol': 'SOL', 'pnl': '45.5', 'close_val': '1045.5'}],
            }
            s.get(app_db.Setting, f'pnlcal:{owner}:USDT:{day.isoformat()}').value = pnl_doc2
            v3r.sync_daily_pnl_v3(s, owner, 'USDT', day, pnl_doc2)

            # Blind spots: backup_records (with real manifest on disk), job_runs, fx_snapshots
            bdir = tmp_path / 'backups'
            b_sub = bdir / 'backup_s2_test'
            b_sub.mkdir(parents=True, exist_ok=True)
            manifest_bytes = json.dumps({
                'app_version': '2.0.0',
                'created_at_bj': '2026-12-20T22:00:00+08:00',
                'database': {'alembic_revision': '0005'},
                'metrics': {'total_bytes': 4096, 'file_count': 2},
            }).encode('utf-8')
            (b_sub / 'manifest.json').write_bytes(manifest_bytes)
            m_sha = hashlib.sha256(manifest_bytes).hexdigest()
            (b_sub / 'manifest.sha256').write_text(f'{m_sha}  manifest.json\n', encoding='ascii')
            assert v3r.sync_backup_record_v3(s, {
                'id': 'backup_s2_test',
                'app_version': '2.0.0',
                'alembic_revision': '0005',
                'manifest_sha256': m_sha,
                'total_bytes': 4096,
                'file_count': 2,
                'created_at_bj': '2026-12-20T22:00:00+08:00',
            }) is True
            s.add(app_db.Batch(id='b_s2_j', owner_id=owner, account_id='acc_s2', filename='j.csv', sha256='hs2j', storage_key='j.csv', status='review'))
            s.flush()
            j_row = app_db.Job(id='job_s2', batch_id='b_s2_j', status='done', attempts=1)
            s.add(j_row)
            s.flush()
            assert v3r.sync_job_run_v3(s, j_row) is True
            assert v3r.sync_fx_snapshot_v3(s, {'rates': {'USD': '1', 'CNY': '7.21'}, 'as_of_date': '2026-12-20'}) is True

        with TestSession() as s:
            p2 = v3r.verify_v3_parity(s, owner_filter=owner, backups_dir=tmp_path / 'backups')
        assert p2['ok'] is True, p2
        assert p2['counts']['position_baselines'] == 0
        assert p2['counts']['cash_balances'] == 1
        assert p2['counts']['fund_proxy_mappings'] == 0
        assert p2['counts']['dca_plans'] == 0
        assert p2['counts']['backup_records'] >= 1
        assert p2['counts']['job_runs'] >= 1
        assert p2['counts']['fx_snapshots'] >= 1
        assert p2['daily_pnl_sum_by_currency']['USDT'] == '45.5'
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()
