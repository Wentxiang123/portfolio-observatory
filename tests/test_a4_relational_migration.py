"""A4 additive relational migration, idempotent backfill & parity reconciliation tests (isolated PG)."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
import uuid

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import v3_models  # noqa: E402, F401
from app import v3_relational as v3r  # noqa: E402


def test_a4_relational_schema_backfill_idempotent_and_parity(tmp_path: Path):
    import hashlib
    import json
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    bdir = tmp_path / 'backups'
    b_sub = bdir / 'backup_a4_synthetic'
    b_sub.mkdir(parents=True, exist_ok=True)
    m_bytes = json.dumps({
        'app_version': '2.0.0',
        'created_at_utc': '2026-12-18T10:00:00+00:00',
        'database': {'alembic_revision': '0005'},
        'metrics': {'total_bytes': 2048, 'file_count': 2},
    }).encode('utf-8')
    (b_sub / 'manifest.json').write_bytes(m_bytes)
    m_sha = hashlib.sha256(m_bytes).hexdigest()
    (b_sub / 'manifest.sha256').write_text(f'{m_sha}  manifest.json\n', encoding='ascii')
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_a4_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        insp = inspect(eng)
        tbls = set(insp.get_table_names())
        for expected in (
            'dca_plans', 'dca_executions', 'transactions', 'transaction_legs',
            'position_baselines', 'cash_balances', 'fund_proxy_mappings',
            'fx_snapshots', 'fx_rates',
            'portfolio_curve_days', 'portfolio_curve_points', 'asset_curve_points',
            'daily_pnl', 'daily_pnl_assets', 'backup_records', 'job_runs',
        ):
            assert expected in tbls, f'Missing v3 table: {expected}'

        owner = 'owner_a4'
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acc_a4', owner_id=owner, name='Broker', platform='moomoo', currency='USD'))
            s.add(app_db.Batch(id='b_a4', owner_id=owner, account_id='acc_a4', filename='f.csv', sha256='ha4', storage_key='f.csv', status='committed'))
            s.flush()
            s.add(app_db.Event(
                id='ev_a4', owner_id=owner, account_id='acc_a4', batch_id='b_a4', source_id='s_a4',
                occurred_at=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
                kind='BUY', symbol='AAPL', currency='USD', quantity=5, price=200, fee=1.5, fee_currency='USD', active=1,
            ))
            s.add(app_db.ManualSnapshot(
                owner_id=owner, account_id='acc_a4', id='ms_a4', symbol='VOO',
                value=5000, profit=300, cost=4700, quantity=10, profit_kind='holding',
                asset_type='etf', market='US', market_symbol='VOO', note='', archived=False,
                as_of=datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc),
            ))
            s.add_all([
                app_db.Setting(key=f'portfolio_cash:{owner}', value={'USD': '1250.50', 'CNY': '8000'}),
                app_db.Setting(key=f'fund_proxy:{owner}', value={'items': {'007466': {'proxy_symbol': '512890.SS', 'ratio': '0.95', 'enabled': True}}}),
                app_db.Setting(key='fx_hist:2026-12-18', value={'rates': {'USD': '1', 'CNY': '7.20'}, 'as_of_date': '2026-12-18'}),
                app_db.Setting(key=f'dca_plans:{owner}', value={'items': [{'id': 'p1', 'symbol': '000001', 'currency': 'CNY', 'amount': '500', 'enabled': True}]}),
                app_db.Setting(key=f'dca_execs:{owner}', value={'items': [{'id': 'de1', 'plan_id': 'p1', 'action_id': 'act1', 'symbol': '000001', 'currency': 'CNY', 'status': 'confirmed', 'amount': '500', 'confirmed_quantity': '300', 'confirmed_price': '1.66'}]}),
                app_db.Setting(key=f'pos_actions:{owner}', value={'items': [{'id': 'act1', 'account_id': 'acc_a4', 'action_type': 'buy_external', 'dca_plan_id': 'p1', 'symbol': '000001', 'currency': 'CNY', 'quantity': '300', 'price': '1.66', 'amount': '500', 'fee': '0.50', 'fee_currency': 'CNY', 'occurred_at': '2026-12-18T15:00:00+08:00'}]}),
                app_db.Setting(key=f'portfolio_live:{owner}:2026-12-18', value={
                    'curve_version': 2, 'latest_seq': 2,
                    'fx_open': {'rates': {'USD': '1', 'CNY': '7.20'}, 'fx_as_of_date': '2026-12-17'},
                    'fx_close': {'rates': {'USD': '1', 'CNY': '7.20'}, 'fx_as_of_date': '2026-12-18'},
                    'fx_dict': {'fx_1': {'rates': {'USD': '1', 'CNY': '7.20'}, 'as_of_date': '2026-12-18'}},
                    'points': [
                        {'ts': 1766016000, 'seq': 1, 'fx_ref': 'fx_1', 'by_currency': {'USD': {'total_assets': '1000'}}},
                        {'ts': 1766019600, 'seq': 2, 'fx_ref': 'fx_1', 'by_currency': {'USD': {'total_assets': '1010'}}},
                    ],
                }),
                app_db.Setting(key=f'livepnl_assets:{owner}:2026-12-18', value={
                    'curve_version': 2, 'latest_seq': 2,
                    'assets': {'stock:AAPL': {'symbol': 'AAPL', 'currency': 'USD', 'points': [{'ts': 1766016000, 'val': '1000', 'pnl': '0'}, {'ts': 1766019600, 'val': '1010', 'pnl': '10'}]}},
                }),
                app_db.Setting(key=f'pnlcal:{owner}:USD:2026-12-18', value={
                    'opening_total': '1000', 'closing_total': '1010', 'net_flow': '0', 'net_pnl': '10',
                    'assets': [{'asset_key': 'stock:AAPL', 'symbol': 'AAPL', 'pnl': '10', 'close_val': '1010'}],
                }),
            ])

        # First backfill run (strictly isolated synthetic backups dir — never reads host var/private/backups!)
        with TestSession.begin() as s:
            c1 = v3r.backfill_all_v3_tables(s, owner_filter=owner, include_backups_dir=bdir)
            p1 = v3r.verify_v3_parity(s, owner_filter=owner, backups_dir=bdir)
        assert p1['ok'] is True, p1
        assert c1['transactions'] == 2
        assert c1['transaction_legs'] == 4  # asset + fee for ev_a4, asset + fee for act1!
        assert c1['fund_proxy_mappings'] == 1
        assert c1['fx_snapshots'] == 2  # open + close/dict/hist deduplicated!
        assert c1['portfolio_curve_points'] == 2
        assert c1['asset_curve_points'] == 2
        assert c1['daily_pnl'] == 1
        assert c1['daily_pnl_assets'] == 1
        assert c1['backup_records'] == 1

        # Second backfill run -> MUST be 100% idempotent with ZERO duplicate rows!
        with TestSession.begin() as s:
            v3r.backfill_all_v3_tables(s, owner_filter=owner, include_backups_dir=bdir)
            p2 = v3r.verify_v3_parity(s, owner_filter=owner, backups_dir=bdir)
        assert p2['ok'] is True
        assert p2['counts'] == p1['counts']

        # Incremental update sync check: mutate cash & daily_pnl -> re-backfill MUST sync & stay ok!
        with TestSession.begin() as s:
            s.get(app_db.Setting, f'portfolio_cash:{owner}').value = {'USD': '1500.00', 'CNY': '8000'}
            s.get(app_db.Setting, f'pnlcal:{owner}:USD:2026-12-18').value = {
                'opening_total': '1000', 'closing_total': '1050', 'net_flow': '0', 'pnl': '50',
                'assets': [{'asset_key': 'stock:AAPL', 'symbol': 'AAPL', 'pnl': '50', 'close_val': '1050'}],
            }
        with TestSession.begin() as s:
            v3r.backfill_all_v3_tables(s, owner_filter=owner, include_backups_dir=bdir)
            p3 = v3r.verify_v3_parity(s, owner_filter=owner, backups_dir=bdir)
        assert p3['ok'] is True, p3
        assert p3['daily_pnl_sum_by_currency']['USD'] == '50'
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()
