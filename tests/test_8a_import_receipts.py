"""8A isolated regression tests: two import paths (strict ledger vs record_only),
commit receipt endpoint (`GET /api/agent/reviews/imports/{group_id}`), manual_snapshot receipt,
retracted group receipt, cross-owner isolation, and legacy batch trace compatibility.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import io
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import config, db, main, pnl_calendar  # noqa: E402
from app.ingestion import ocr_slot  # noqa: E402
from app.ingestion.models import ImportExtractionJob  # noqa: E402


@pytest.fixture
def env_8a(monkeypatch, tmp_path):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    priv = tmp_path / 'private'
    priv.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, 'PRIVATE', priv)
    import app.ingestion.routes as ing_routes
    monkeypatch.setattr(ing_routes, 'PRIVATE', priv)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    try:
        yield client, owner, priv
    finally:
        with db.Session.begin() as s:
            for job in s.query(ImportExtractionJob).filter(
                ImportExtractionJob.owner_id == owner,
                ImportExtractionJob.status.in_(['queued', 'running']),
            ).all():
                job.status = 'cancelled'
                job.lease_until = None


def _seed_oct31_opening_account(owner: str, acct_id: str) -> None:
    """Seed Section 1.3 opening state (Cash 3500, AAA 100@40, BBB 50@50 = 10000 USD)."""
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Synth 8A USD', platform='ibkr', currency='USD'))
        bat = db.Batch(
            id=str(uuid4()), owner_id=owner, account_id=acct_id,
            filename='oct_open.csv', sha256='9' * 64, storage_key='oct_open.csv',
            status='committed', version=2, payload={},
        )
        s.add(bat)
        s.flush()
        for sid, hr, kind, sym, qty, px in (
            ('oct_open_cash', 9, 'OPENING', 'USD', Decimal('10000'), Decimal('1')),
            ('oct_buy_aaa', 10, 'BUY', 'AAA', Decimal('100'), Decimal('40')),
            ('oct_buy_bbb', 10, 'BUY', 'BBB', Decimal('50'), Decimal('50')),
        ):
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat.id,
                source_id=sid, occurred_at=datetime(2026, 10, 31, hr, 0, tzinfo=timezone.utc),
                kind=kind, symbol=sym, currency='USD', quantity=qty, price=px,
                fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
            ))


def test_8a_path1_strict_ledger_commit_receipt_and_retract_and_owner_isolation(env_8a, monkeypatch):
    """Path 1 (Section 4.1): Full strict ledger commit of Section 1.3 November statement ->
    receipt returns exact counts, USD, 2026-11, Event items, idempotent replay, retracted status, and 404 cross-owner."""
    client, owner, _priv = env_8a
    acct_id = str(uuid4())
    _seed_oct31_opening_account(owner, acct_id)

    csv_body = (
        'external_ref,occurred_at,row_type,kind,symbol,currency,quantity,price,gross_amount,fee,fee_currency\n'
        ',2026-11-01T00:00:00Z,opening_balance,,USD,USD,,,3500,,\n'
        'dep_nov,2026-11-12T01:00:00Z,,DEPOSIT,USD,USD,2000,1,2000,0,USD\n'
        'buy_aaa_nov,2026-11-12T14:45:00Z,,BUY,AAA,USD,50,40,2000,2,USD\n'
        'sell_aaa_nov,2026-11-24T14:45:00Z,,SELL,AAA,USD,50,38,1900,1,USD\n'
        'div_aaa_nov,2026-11-24T15:00:00Z,,DIVIDEND,AAA,USD,15,1,15,0,USD\n'
        'fee_nov,2026-11-24T15:05:00Z,,FEE,USD,USD,5,1,5,0,USD\n'
        ',2026-11-30T23:59:59Z,closing_balance,,USD,USD,,,5407,,\n'
    ).encode('utf-8')

    up = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_ledger.csv', csv_body, 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up.status_code == 200, up.text
    src_id = up.json()['id']

    rev = client.put(
        f'/api/ingestion/sources/{src_id}/review',
        json={'selected_account_id': acct_id, 'selected_mode': 'ledger'},
    )
    assert rev.status_code == 200, rev.text
    det = rev.json()
    assert det['hard_blocks'] == [], det['hard_blocks']
    assert det['balance_checks']['reconciled'] is True

    c1 = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': det['latest_version_no'],
            'preview_digest': det['preview_digest'],
            'idempotency_key': '8a-ledger-commit-1',
            'mode': 'ledger',
            'account_id': acct_id,
        },
    )
    assert c1.status_code == 200, c1.text
    grp_id = c1.json()['commit_group_id']
    batch_id = c1.json()['batch_id']
    assert grp_id and batch_id

    # Idempotent replay returns same commit_group_id
    c2 = client.post(
        f'/api/ingestion/sources/{src_id}/commit',
        json={
            'version_no': det['latest_version_no'],
            'preview_digest': det['preview_digest'],
            'idempotency_key': '8a-ledger-commit-1',
            'mode': 'ledger',
            'account_id': acct_id,
        },
    )
    assert c2.status_code == 200 and c2.json()['already_committed'] is True
    assert c2.json()['commit_group_id'] == grp_id

    # Receipt endpoint verifies full lineage, counts, months, currencies & actions (NO raw file bytes!)
    rcpt = client.get(f'/api/agent/reviews/imports/{grp_id}')
    assert rcpt.status_code == 200, rcpt.text
    r = rcpt.json()
    assert r['commit_group_id'] == grp_id
    assert r['batch_id'] == batch_id
    assert r['write_mode'] == 'ledger'
    assert r['status'] == 'committed'
    assert r['is_retracted'] is False
    assert r['counts']['written'] == 5
    assert r['counts']['record_only'] == 0
    assert r['counts']['verification'] == 2
    assert r['currencies'] == ['USD']
    assert r['affected_months'] == ['2026-11']
    assert r['actions']['can_view_trades'] is True
    assert r['actions']['can_view_portfolio'] is False
    assert r['actions']['default_month'] == '2026-11'
    assert len(r['items']) == 5
    assert all(it['target_kind'] == 'event' and it['source_row_id'] for it in r['items'])

    # Cross-owner isolation: another owner MUST receive 404!
    other_owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', other_owner)
    assert client.get(f'/api/agent/reviews/imports/{grp_id}').status_code == 404
    monkeypatch.setenv('LOCAL_OWNER', owner)

    # Retract -> receipt marks historical retracted state clearly!
    assert client.post(f'/api/ingestion/commit-groups/{grp_id}/retract').status_code == 200
    r_ret = client.get(f'/api/agent/reviews/imports/{grp_id}').json()
    assert r_ret['status'] == 'retracted'
    assert r_ret['is_retracted'] is True
    assert r_ret['actions']['can_view_trades'] is False
    assert r_ret['actions']['can_view_portfolio'] is False
    assert '已撤回' in r_ret['impact_explanation']


def test_8a_path2_record_only_isolation_and_mode_kind_mismatch_guard(env_8a):
    """Path 2 (Section 4.1): record_only accepts BUY/SELL only, never mutates ledger Events,
    cash, positions, or existing net PnL, and rejects unexcluded DEPOSIT/DIVIDEND/FEE via mode_kind_mismatch."""
    client, owner, _priv = env_8a
    acct_id = str(uuid4())
    _seed_oct31_opening_account(owner, acct_id)
    # Seed a settled daily PnL day before record_only commit so we can prove existing net_pnl is unchanged
    with db.Session.begin() as s:
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        s.merge(db.Setting(
            key=pnl_calendar.day_setting_key(owner, 'USD', '2026-11-10'),
            value={
                'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar',
                'fee_attribution_version': 1, 'currency': 'USD', 'date': '2026-11-10',
                'timezone': 'Asia/Shanghai', 'status': 'final', 'calculation_version': 2,
                'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': '10000', 'closing_total': '10120', 'net_flow': '0',
                'net_pnl': '120', 'pnl': '120', 'unattributed_pnl': '0',
                'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                'assets': [{
                    'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '120',
                    'fee_attribution_version': 1, 'fee_basis': 'zero_fee',
                    'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0', 'fee_evidence_keys': [],
                }],
            },
        ))

    dash_before_resp = client.get(f'/api/dashboard/{acct_id}')
    assert dash_before_resp.status_code == 200, dash_before_resp.text
    dash_before = dash_before_resp.json()
    assert Decimal(str(dash_before['cash'])) == Decimal('3500')
    pos_before = {p['symbol']: Decimal(str(p['quantity'])) for p in dash_before['positions']}
    assert pos_before == {'AAA': Decimal('100'), 'BBB': Decimal('50')}

    attr_before_resp = client.get('/api/analytics/attribution', params={
        'from': '2026-11-10', 'to': '2026-11-10', 'currency': 'USD',
    })
    assert attr_before_resp.status_code == 200, attr_before_resp.text
    attr_before = attr_before_resp.json()
    assert Decimal(attr_before['data']['net_pnl']) == Decimal('120')

    # 1) Mixed cashflow file in record_only without excluding DEPOSIT/DIVIDEND/FEE -> MUST hard-block!
    mixed_csv = (
        'external_ref,occurred_at,kind,symbol,currency,quantity,price,gross_amount,fee,fee_currency\n'
        'dep_ro,2026-11-12T01:00:00Z,DEPOSIT,USD,USD,2000,1,2000,0,USD\n'
        'buy_ro,2026-11-12T14:45:00Z,BUY,AAA,USD,50,40,2000,2,USD\n'
        'sell_ro,2026-11-24T14:45:00Z,SELL,AAA,USD,50,38,1900,1,USD\n'
    ).encode('utf-8')
    src_mix = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_mixed_ro.csv', mixed_csv, 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    rev_blk = client.put(
        f'/api/ingestion/sources/{src_mix}/review',
        json={'selected_account_id': acct_id, 'selected_mode': 'record_only'},
    ).json()
    assert any(b['code'] == 'mode_kind_mismatch' for b in rev_blk['hard_blocks'])
    # Attempting forced commit MUST fail (422) and write ZERO ledger Events!
    assert client.post(
        f'/api/ingestion/sources/{src_mix}/commit',
        json={
            'version_no': rev_blk['latest_version_no'],
            'preview_digest': rev_blk['preview_digest'],
            'idempotency_key': '8a-ro-force-fail',
            'mode': 'record_only',
            'account_id': acct_id,
        },
    ).status_code == 422

    # 2) Explicitly exclude non-trade cashflows -> record_only commits cleanly with ZERO Event writes!
    rev_ok = client.put(
        f'/api/ingestion/sources/{src_mix}/review',
        json={
            'selected_account_id': acct_id,
            'selected_mode': 'record_only',
            'exclude_non_trade_cashflows': True,
        },
    ).json()
    assert rev_ok['hard_blocks'] == []
    cm = client.post(
        f'/api/ingestion/sources/{src_mix}/commit',
        json={
            'version_no': rev_ok['latest_version_no'],
            'preview_digest': rev_ok['preview_digest'],
            'idempotency_key': '8a-ro-commit-1',
            'mode': 'record_only',
            'account_id': acct_id,
        },
    )
    assert cm.status_code == 200, cm.text
    grp_id = cm.json()['commit_group_id']

    # Verify ledger Events, cash, positions, AND existing net PnL are identically unchanged!
    with db.Session() as s:
        assert s.query(db.Event).filter_by(owner_id=owner, account_id=acct_id, active=1).count() == 3
    dash_after_resp = client.get(f'/api/dashboard/{acct_id}')
    assert dash_after_resp.status_code == 200, dash_after_resp.text
    dash_after = dash_after_resp.json()
    assert Decimal(str(dash_after['cash'])) == Decimal('3500')
    pos_after = {p['symbol']: Decimal(str(p['quantity'])) for p in dash_after['positions']}
    assert pos_after == pos_before == {'AAA': Decimal('100'), 'BBB': Decimal('50')}
    attr_after_resp = client.get('/api/analytics/attribution', params={
        'from': '2026-11-10', 'to': '2026-11-10', 'currency': 'USD',
    })
    assert attr_after_resp.status_code == 200, attr_after_resp.text
    attr_after = attr_after_resp.json()
    assert Decimal(attr_after['data']['net_pnl']) == Decimal(attr_before['data']['net_pnl']) == Decimal('120')

    # Receipt explains "导入成功，收益为何没变" clearly!
    r = client.get(f'/api/agent/reviews/imports/{grp_id}').json()
    assert r['write_mode'] == 'record_only'
    assert r['counts']['record_only'] == 2
    assert r['counts']['written'] == 0
    assert r['counts']['excluded'] == 1
    assert '不修改持仓、现金或组合净收益' in r['impact_explanation']


def test_8a_manual_snapshot_receipt_has_no_trades_action(env_8a):
    """manual_snapshot commit has batch_id=None, can_view_trades=False, can_view_portfolio=True."""
    client, owner, priv = env_8a
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Snap 8A USD', platform='IBKR', currency='USD'))

    buf = io.BytesIO()
    Image.new('RGB', (80, 80), color=(215, 215, 215)).save(buf, format='PNG')
    pkg_id = client.post('/api/ingestion/packages', json={'title': '8A Snap Pkg', 'currency_hint': 'USD'}).json()['id']
    aid = client.post(
        f'/api/ingestion/sources/{pkg_id}/attachments',
        files={'file': ('snap.png', buf.getvalue(), 'image/png')},
    ).json()['attachment']['id']
    assert client.post(f'/api/ingestion/sources/{pkg_id}/extract').status_code == 202
    assert ocr_slot.run_one_extraction_job(
        private_dir=priv,
        source_id_filter=pkg_id,
        ocr_exec_fn=lambda *a, **kw: {
            'ok': True, 'cancelled': False, 'timed_out': False, 'weights_available': True,
            'pages': [{
                'attachment_id': aid, 'page_no': 1, 'status': 'ok', 'orig_width': 80, 'orig_height': 80,
                'rec_items': [{'text': '持仓 AAPL 数量 10 股 市值 2250 USD 2026-11-20T16:00:00+08:00', 'confidence': 0.99, 'polygon': [[0, 0], [80, 0], [80, 20], [0, 20]]}],
                'unread_boxes': [],
            }],
            'failed_pages': [],
        },
    ) is True

    rv = client.put(
        f'/api/ingestion/sources/{pkg_id}/review',
        json={'selected_account_id': acct_id, 'selected_mode': 'manual_snapshot', 'snapshot_currency': 'USD', 'excluded_row_indices': []},
    ).json()
    cm = client.post(
        f'/api/ingestion/sources/{pkg_id}/commit',
        json={
            'version_no': rv['latest_version_no'],
            'preview_digest': rv['preview_digest'],
            'idempotency_key': '8a-snap-commit-1',
            'mode': 'manual_snapshot',
            'account_id': acct_id,
            'snapshot_currency': 'USD',
            'excluded_row_indices': [],
        },
    )
    assert cm.status_code == 200, cm.text
    grp_id = cm.json()['commit_group_id']

    r = client.get(f'/api/agent/reviews/imports/{grp_id}').json()
    assert r['write_mode'] == 'manual_snapshot'
    assert r['batch_id'] is None
    assert r['actions']['can_view_trades'] is False
    assert r['actions']['can_view_portfolio'] is True
    assert r['actions']['can_open_original'] is False  # package must use attachment viewer, not single-file /original
    assert r['affected_months'] == ['2026-11']
    assert r['month_currency_pairs'] == [{'month': '2026-11', 'currency': 'USD'}]
    assert r['counts']['written'] == 1
