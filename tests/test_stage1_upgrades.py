"""Stage 1 upgrades verification: audit labels, backup route, and moomoo Changes in Cash parser (100% synthetic)."""
from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import moomoo_pdf  # noqa: E402
from app import system_status  # noqa: E402


def test_audit_action_labels_cover_profile_and_backup_actions():
    labels = system_status.AUDIT_ACTION_LABELS
    for key in ('profile_bind', 'profile_rebind', 'profile_update', 'profile_preferences', 'profile_patch', 'profile_preference', 'backup_create', 'v3_sync'):
        assert key in labels and labels[key].strip(), f'Missing audit label: {key}'


def _synthetic_trades_page(price: str = '100.00', qty: str = '1', amt: str = '100.00', fee: str = '1.00', net: str = '-101.00') -> str:
    return '\n'.join([
        'Monthly Statement of Universal Account (0000) - Securities',
        'Base Currency: USD',
        'Trades - Securities',
        'Direction Symbol Exchange/Market Currency Date/Time Price Quantity Amount',
        'Acme Corp 2026/10/02',
        f'Buy to Open US USD {price} {qty} {amt}',
        'ACME 10:00:00',
        f'USD Total Subtotal: {fee} Number of Transactions: 1 Transaction Amount: {amt} Net Transaction Amount: {net}',
        'USD Total',
        f'Total of Transaction Fee: {fee} Number of Transactions: 1 Transactions Amount: {amt} Net Transactions Amount: {net}',
    ])


def test_moomoo_changes_in_cash_single_currency_reconciled_ledger_ready():
    p1 = _synthetic_trades_page(price='100.00', qty='1', amt='100.00', fee='1.00', net='-101.00')
    p2 = '\n'.join([
        'Changes in Cash',
        'USD Date/Time Type Amount Comment',
        '- Buy Amount -100.00',
        'Starting Cash 0.00',
        '- Buy Fee -1.00',
        'Ending Cash 99.00',
        '- Sell Amount 0.00',
        'Ending Settled Cash 99.00',
        '- Sell Fee 0.00',
        'Ending Unsettled Cash 0.00',
        '2026/10/01 09:00:00 Deposit +200.00',
        'USD Total 99.00',
        'Ending Positions',
    ])
    res = moomoo_pdf.parse_moomoo_english_statement_pages([p1, p2], account_currency='USD')
    ss = res['statement_summary']
    assert ss['reconciled'] is True
    assert ss['cash_reconciled'] is True
    assert ss['cash_has_fx_exchange'] is False
    assert ss['cash_movement_count'] == 1
    assert ss['ledger_ready'] is True
    assert res['cash_changes']['issues'] == []


def test_moomoo_changes_in_cash_fx_exchange_blocks_ledger_ready():
    p1 = _synthetic_trades_page(price='100.00', qty='1', amt='100.00', fee='1.00', net='-101.00')
    p2 = '\n'.join([
        'Changes in Cash',
        'MYR Date/Time Type Amount Comment',
        '- Buy Amount 0.00',
        'Starting Cash 0.00',
        '- Buy Fee 0.00',
        'Ending Cash 50.00',
        '- Sell Amount 0.00',
        'Ending Settled Cash 50.00',
        '- Sell Fee 0.00',
        'Ending Unsettled Cash 0.00',
        '2026/10/01 09:00:00 Deposit +500.00',
        '2026/10/01 10:00:00 Auto Currency Exchange -450.00 (MYR -> USD)',
        'MYR Total 50.00',
        'USD Date/Time Type Amount Comment',
        '- Buy Amount -100.00',
        'Starting Cash 0.00',
        '- Buy Fee -1.00',
        'Ending Cash 4.00',
        '- Sell Amount 0.00',
        'Ending Settled Cash 4.00',
        '- Sell Fee 0.00',
        'Ending Unsettled Cash 0.00',
        '2026/10/01 10:00:00 Auto Currency Exchange +105.00 (MYR -> USD)',
        'USD Total 4.00',
        'Ending Positions',
    ])
    res = moomoo_pdf.parse_moomoo_english_statement_pages([p1, p2], account_currency='USD')
    ss = res['statement_summary']
    assert ss['cash_reconciled'] is True
    assert ss['cash_has_fx_exchange'] is True
    assert ss['cash_movement_count'] == 3
    assert ss['ledger_ready'] is False


def test_moomoo_changes_in_cash_detects_unbalanced_ending_cash():
    p1 = _synthetic_trades_page(price='100.00', qty='1', amt='100.00', fee='1.00', net='-101.00')
    p2 = '\n'.join([
        'Changes in Cash',
        'USD Date/Time Type Amount Comment',
        '- Buy Amount -100.00',
        'Starting Cash 0.00',
        '- Buy Fee -1.00',
        'Ending Cash 500.00',
        '- Sell Amount 0.00',
        'Ending Settled Cash 500.00',
        '- Sell Fee 0.00',
        'Ending Unsettled Cash 0.00',
        '2026/10/01 09:00:00 Deposit +200.00',
        'USD Total 500.00',
        'Ending Positions',
    ])
    res = moomoo_pdf.parse_moomoo_english_statement_pages([p1, p2], account_currency='USD')
    ss = res['statement_summary']
    assert ss['cash_reconciled'] is False
    assert ss['ledger_ready'] is False
    assert res['cash_changes']['issues']


def test_system_backup_endpoint_calls_backup_runner(monkeypatch):
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    import sys as _sys
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import backup_service as br
    from app import db as app_db
    from app import main as app_main

    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    monkeypatch.setenv('LOCAL_OWNER', 'legacy')
    monkeypatch.setattr(app_main, 'Session', TestSession)
    monkeypatch.setattr(app_main, 'require_active_owner', lambda: 'legacy')

    called = {}

    def _fake_backup(**kwargs):
        called.update(kwargs)
        return {
            'backup_dir': str(ROOT / 'var' / 'private' / 'backups' / 'backup_synthetic_test'),
            'manifest_sha256': 'a' * 64,
            'manifest': {
                'app_version': '2.0.0',
                'created_at_bj': '2026-12-20T22:00:00+08:00',
                'database': {'alembic_revision': '0005'},
                'metrics': {'total_bytes': 12345, 'file_count': 3},
            },
        }

    monkeypatch.setattr(br, 'run_backup', _fake_backup)
    try:
        client = TestClient(app_main.app, client=('127.0.0.1', 50000), base_url='http://127.0.0.1:8000')
        resp = client.post('/api/system/backup', json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body['ok'] is True
        assert body['id'] == 'backup_synthetic_test'
        assert body['total_bytes'] == 12345
        assert 'db_url' in called
    finally:
        eng.dispose()
