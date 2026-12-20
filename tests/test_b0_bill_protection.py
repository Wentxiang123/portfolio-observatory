"""B0 Bill Protection comprehensive regression suite (100% synthetic, isolated PostgreSQL).

Covers:
- Explicit absolute timestamps (`Z`, `+08:00`, `-04:00`) & legacy pre-B0 rows are 100% immutable
  across defaults, form offsets, review saves, and `closing_at`.
- Naive timestamps resolved per-row in IANA `America/New_York` (EST winter & EDT summer).
- DST spring-forward nonexistent & fall-back ambiguous times blocked in `review`.
- Beijing cross-day attribution (`is_cross_day=True`).
- `POST /api/import-source` defaults (`timezone_mode='auto'`, `auto_commit=False`).
- Conflicting evidence, FX exchange / unbalanced cash block auto-commit.
- Duplicate upload, duplicate commit on same batch, auto-commit failure rollback, retract & re-import.
- Exact DB UTC timestamps AND cash/holding balances asserted directly.
- Read-only `scripts/audit_batch_timestamps.py` verified against isolated DB & uploads.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal as D
import io
import os
from pathlib import Path
import sys
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db as app_db  # noqa: E402
from app import import_jobs as ij  # noqa: E402
from app import main as app_main  # noqa: E402
from app.domain import FIELDS  # noqa: E402
from app import moomoo_pdf as mmp  # noqa: E402
from app.position_events import load_position_actions  # noqa: E402
from app.statement_detector import (  # noqa: E402
    build_timestamp_view,
    resolve_naive_local_dt_in_tz,
)
from scripts.audit_batch_timestamps import audit_batches  # noqa: E402


def _csv_bytes(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, FIELDS, extrasaction='ignore')
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode('utf-8')


def _isolated_env():
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_b0_' + uuid.uuid4().hex[:10]
    with eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    isolated = eng.execution_options(schema_translate_map={None: schema})
    app_db.Base.metadata.create_all(isolated)
    app_db.Session.configure(bind=isolated)
    return eng, schema, isolated


def _teardown_env(eng, schema: str) -> None:
    app_db.Session.configure(bind=app_db.engine)
    with eng.begin() as c:
        c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
    eng.dispose()


def _moomoo_pages_custom(
    *,
    entity: str = 'Moomoo Financial Inc.',
    base_cur: str = 'USD',
    trades: list[tuple[str, str, str, str, str, str]],
    include_cash: bool = False,
    cash_end: str = '0.00',
    has_fx: bool = False,
) -> list[str]:
    """Build synthetic moomoo statement pages. `trades`: `(sym, date, time, qty, px, amt)`."""
    lines = [
        'Monthly Statement of Universal Account',
        'Nov 2026',
        f'Base Currency: {base_cur}',
        entity,
        'Trades - Securities',
    ]
    tot_amt = D(0)
    tot_fee = D(0)
    tot_net = D(0)
    for sym, dt, tm, qty, px, amt in trades:
        fee = D('1.00')
        amt_d = D(amt)
        net_d = -(amt_d + fee)
        tot_amt += amt_d
        tot_fee += fee
        tot_net += net_d
        lines += [
            f'{sym} CORP {dt}',
            f'Buy to Open US USD {px} {qty} {amt}',
            f'{sym} {tm}',
            f'USD Total Subtotal: {fee:.2f} Number of Transactions: 1 Transaction Amount: {amt_d:.2f} Net Transaction Amount: {net_d:.2f}',
        ]
    lines += [
        'USD Total',
        f'Total of Transaction Fee: {tot_fee:.2f} Number of Transactions: {len(trades)} Number of Orders: {len(trades)} Transactions Amount: {tot_amt:.2f} Net Transactions Amount: {tot_net:.2f}',
    ]
    if include_cash:
        lines += [
            'Changes in Cash',
            'USD Date/Time Type Amount Comment',
            'Starting Cash 500.00',
            f'Ending Cash {cash_end}',
            f'Ending Settled Cash {cash_end}',
            'Ending Unsettled Cash 0.00',
            f'- Buy Amount {-tot_amt:.2f}',
            f'- Buy Fee {-tot_fee:.2f}',
        ]
        if has_fx:
            lines.append('2026/11/01 10:00:00 Currency Exchange 200.00 MYR to USD')
        lines.append(f'USD Total {cash_end}')
    return ['\n'.join(lines)]


def test_b0_explicit_timestamps_immutable_and_cross_day(tmp_path: Path):
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_exp'
        tok = app_db.request_owner.set(owner)
        try:
            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                patch.object(ij, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                rows = [
                    {
                        'source_id': 'exp-dep-z', 'occurred_at': '2026-10-06T01:00:00Z',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '1000', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    },
                    {
                        'source_id': 'exp-buy-bj', 'occurred_at': '2026-10-06T10:00:00+08:00',
                        'kind': 'BUY', 'symbol': 'AAPL', 'currency': 'USD',
                        'quantity': '2', 'price': '100', 'fee': '1', 'fee_currency': 'USD',
                    },
                    {
                        # US EDT evening -> crosses day into Beijing 2026-10-07!
                        'source_id': 'exp-buy-edt', 'occurred_at': '2026-10-06T22:00:00-04:00',
                        'kind': 'BUY', 'symbol': 'MSFT', 'currency': 'USD',
                        'quantity': '1', 'price': '200', 'fee': '1', 'fee_currency': 'USD',
                    },
                ]
                # Default auto_commit=False & timezone_mode='auto' MUST stay in review even when valid!
                r = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'moomoo',
                        'currency': 'USD',
                        'sync_parse': 'true',
                        # Accidental form offset in auto mode MUST be ignored!
                        'timezone_offset': '-05:00',
                    },
                    files={'file': ('explicit.csv', _csv_bytes(rows), 'text/csv')},
                )
                assert r.status_code == 200, r.text
                b = r.json()
                assert b['status'] == 'review'
                assert b['auto_committed'] is False
                assert b['payload']['requires_timezone_confirm'] is False

                # Check evidence invariants & cross-day Beijing attribution
                ts_by_id = {t['source_id']: t for t in b['timestamp_rows']}
                assert ts_by_id['exp-dep-z']['has_explicit_tz'] is True
                assert ts_by_id['exp-dep-z']['raw_occurred_at'] == '2026-10-06T01:00:00Z'
                assert ts_by_id['exp-dep-z']['raw_local_dt'] is None
                assert ts_by_id['exp-dep-z']['utc_iso'] == '2026-10-06T01:00:00+00:00'

                assert ts_by_id['exp-buy-bj']['utc_iso'] == '2026-10-06T02:00:00+00:00'
                assert ts_by_id['exp-buy-bj']['is_cross_day'] is False

                assert ts_by_id['exp-buy-edt']['utc_iso'] == '2026-10-07T02:00:00+00:00'
                assert ts_by_id['exp-buy-edt']['bj_display'] == '2026-10-07 10:00:00 +08:00'
                assert ts_by_id['exp-buy-edt']['attribution_date'] == '2026-10-07'
                assert ts_by_id['exp-buy-edt']['is_cross_day'] is True

                for rr in b['payload']['rows']:
                    assert rr['evidence']['has_explicit_tz'] is True
                    assert 'raw_local_dt' not in rr['evidence']

                # Set explicit closing_at on batch & save review with manual_override -> MUST NOT rewrite ANY timestamp!
                with app_db.Session.begin() as s:
                    db_b = s.get(app_db.Batch, b['id'])
                    db_b.payload = {
                        **db_b.payload,
                        'closing_at': '2026-10-07T02:00:00Z',
                    }
                r_rev = client.put(
                    f"/api/batches/{b['id']}",
                    json={
                        'version': b['version'],
                        'rows': b['payload']['rows'],
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'America/New_York',
                        'timezone_confirmed': True,
                        'mode': 'ledger',
                    },
                )
                assert r_rev.status_code == 200, r_rev.text
                rev = r_rev.json()
                assert rev['payload']['closing_at'] == '2026-10-07T02:00:00Z'
                rev_ts = {t['source_id']: t for t in rev['timestamp_rows']}
                assert rev_ts['exp-dep-z']['utc_iso'] == '2026-10-06T01:00:00+00:00'
                assert rev_ts['exp-buy-bj']['utc_iso'] == '2026-10-06T02:00:00+00:00'
                assert rev_ts['exp-buy-edt']['utc_iso'] == '2026-10-07T02:00:00+00:00'
                assert rev['preview']['cash'] == '598'

                # Commit & verify DB UTC + cash/holdings balances
                r_c = client.post(f"/api/batches/{b['id']}/commit", json={'version': rev['version'], 'mode': 'ledger'})
                assert r_c.status_code == 200, r_c.text
                assert r_c.json()['ok'] is True

                # Duplicate commit on same batch is idempotent!
                r_c2 = client.post(f"/api/batches/{b['id']}/commit", json={'version': rev['version'], 'mode': 'ledger'})
                assert r_c2.status_code == 200
                assert r_c2.json()['already_committed'] is True

                with app_db.Session() as s:
                    evs = {e.source_id: e for e in s.scalars(select(app_db.Event).where(app_db.Event.batch_id == b['id']))}
                    assert len(evs) == 3
                    assert evs['exp-dep-z'].occurred_at.astimezone(timezone.utc) == datetime(2026, 10, 6, 1, 0, tzinfo=timezone.utc)
                    assert evs['exp-buy-bj'].occurred_at.astimezone(timezone.utc) == datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)
                    assert evs['exp-buy-edt'].occurred_at.astimezone(timezone.utc) == datetime(2026, 10, 7, 2, 0, tzinfo=timezone.utc)
                    dash = app_main.snapshot(s, b['account_id'])
                    assert D(dash['cash']) == D('598')
                    pos_map = {p['symbol']: D(p['quantity']) for p in dash['positions']}
                    assert pos_map == {'AAPL': D('2'), 'MSFT': D('1')}

                # Audit script verifies read-only mode & exact cross-day / impact scope
                report = audit_batches(
                    db_url=os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}',
                    uploads_dir=tmp_path / 'uploads',
                    batch_id=b['id'],
                )
                assert report['read_only_verified'] is True
                assert report['batch_count'] == 1
                assert report['cross_day_count'] == 1
                assert report['insufficient_evidence_count'] == 0
                rep_rows = {x['source_id']: x for x in report['batches'][0]['rows']}
                assert rep_rows['exp-buy-edt']['is_cross_day'] is True
                assert rep_rows['exp-buy-edt']['impact_scope'] == 'ledger_cash_and_positions'
                assert rep_rows['exp-buy-edt']['stored_utc'] == '2026-10-07T02:00:00+00:00'
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)


def test_b0_legacy_row_without_flag_is_immutable(tmp_path: Path):
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_leg'
        tok = app_db.request_owner.set(owner)
        try:
            with app_db.Session.begin() as s:
                s.add(app_db.Account(id='acc_leg', owner_id=owner, name='MM', platform='moomoo', currency='USD'))
                s.add(app_db.Batch(
                    id='b_leg', owner_id=owner, account_id='acc_leg', filename='legacy.csv',
                    sha256='h_leg', storage_key='legacy.csv', status='review', version=1,
                    payload={
                        'closing_at': '2026-08-01T12:00:00Z',
                        'rows': [{
                            'source_id': 'leg-1',
                            'occurred_at': '2026-08-01T12:00:00Z',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                            'evidence': {'manual': True},
                        }],
                    },
                ))
            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                r = client.put(
                    '/api/batches/b_leg',
                    json={
                        'version': 1,
                        'rows': [{
                            'source_id': 'leg-1',
                            'occurred_at': '2026-08-01T12:00:00Z',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                        }],
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'Asia/Shanghai',
                        'timezone_confirmed': True,
                    },
                )
                assert r.status_code == 200, r.text
                res = r.json()
                assert res['payload']['closing_at'] == '2026-08-01T12:00:00Z'
                assert res['timestamp_rows'][0]['has_explicit_tz'] is True
                assert res['timestamp_rows'][0]['utc_iso'] == '2026-08-01T12:00:00+00:00'

                # Audit flags missing original voucher & missing pre-B0 has_explicit_tz flag
                rep = audit_batches(
                    db_url=os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}',
                    uploads_dir=tmp_path / 'uploads',
                    batch_id='b_leg',
                )
                assert rep['insufficient_evidence_count'] == 1
                assert '缺失' in rep['batches'][0]['rows'][0]['note']
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)


def test_b0_naive_ny_winter_summer_and_dst_boundaries(tmp_path: Path):
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_dst'
        tok = app_db.request_owner.set(owner)
        try:
            # Direct unit check for DST boundaries
            iso_w, err_w = resolve_naive_local_dt_in_tz('2026-01-15T10:00:00', 'America/New_York')
            assert err_w is None and iso_w == '2026-01-15T10:00:00-05:00'
            iso_s, err_s = resolve_naive_local_dt_in_tz('2026-07-15T10:00:00', 'America/New_York')
            assert err_s is None and iso_s == '2026-07-15T10:00:00-04:00'
            iso_gap, err_gap = resolve_naive_local_dt_in_tz('2026-03-08T02:30:00', 'America/New_York')
            assert iso_gap is None and err_gap == 'nonexistent'
            iso_amb, err_amb = resolve_naive_local_dt_in_tz('2026-11-01T01:30:00', 'America/New_York')
            assert iso_amb is None and err_amb == 'ambiguous'

            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                patch.object(ij, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                # 1. Mixed winter/summer naive CSV: auto_commit=True MUST stay in review!
                ws_rows = [
                    {
                        'source_id': 'ny-dep', 'occurred_at': '2026-01-15T10:00:00',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '500', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    },
                    {
                        'source_id': 'ny-buy', 'occurred_at': '2026-07-15T10:00:00',
                        'kind': 'BUY', 'symbol': 'NVDA', 'currency': 'USD',
                        'quantity': '1', 'price': '100', 'fee': '2', 'fee_currency': 'USD',
                    },
                ]
                r = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'moomoo', 'currency': 'USD',
                        'sync_parse': 'true', 'auto_commit': 'true',
                    },
                    files={'file': ('naive_ws.csv', _csv_bytes(ws_rows), 'text/csv')},
                )
                assert r.status_code == 200, r.text
                b = r.json()
                assert b['status'] == 'review' and b['auto_committed'] is False
                assert b['payload']['requires_timezone_confirm'] is True
                assert all(rr['evidence']['has_explicit_tz'] is False for rr in b['payload']['rows'])
                assert b['payload']['rows'][0]['evidence']['raw_local_dt'] == '2026-01-15T10:00:00'

                # Resolve via manual_override America/New_York -> winter -05:00 (15:00Z) & summer -04:00 (14:00Z)
                r_rev1 = client.put(
                    f"/api/batches/{b['id']}",
                    json={
                        'version': b['version'], 'rows': b['payload']['rows'],
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'America/New_York',
                        'timezone_confirmed': True,
                        'mode': 'ledger',
                    },
                )
                assert r_rev1.status_code == 200, r_rev1.text
                rv1 = r_rev1.json()
                ts1 = {t['source_id']: t for t in rv1['timestamp_rows']}
                assert ts1['ny-dep']['utc_iso'] == '2026-01-15T15:00:00+00:00'
                assert ts1['ny-buy']['utc_iso'] == '2026-07-15T14:00:00+00:00'
                assert rv1['preview']['cash'] == '398'

                # Second save is 100% idempotent!
                r_rev2 = client.put(
                    f"/api/batches/{b['id']}",
                    json={
                        'version': rv1['version'], 'rows': rv1['payload']['rows'],
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'America/New_York',
                        'timezone_confirmed': True,
                        'mode': 'ledger',
                    },
                )
                assert r_rev2.status_code == 200
                ts2 = {t['source_id']: t for t in r_rev2.json()['timestamp_rows']}
                assert ts2['ny-dep']['utc_iso'] == '2026-01-15T15:00:00+00:00'
                assert ts2['ny-buy']['utc_iso'] == '2026-07-15T14:00:00+00:00'

                # 2. DST spring-forward nonexistent & fall-back ambiguous MUST be blocked!
                dst_rows = [
                    {
                        'source_id': 'dst-gap', 'occurred_at': '2026-03-08T02:30:00',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '10', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    },
                    {
                        'source_id': 'dst-amb', 'occurred_at': '2026-11-01T01:30:00',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '20', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    },
                ]
                r_dst = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'Other', 'currency': 'USD',
                        'sync_parse': 'true', 'auto_commit': 'true',
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'America/New_York',
                        'timezone_confirmed': 'true',
                    },
                    files={'file': ('dst_edge.csv', _csv_bytes(dst_rows), 'text/csv')},
                )
                assert r_dst.status_code == 200, r_dst.text
                bd = r_dst.json()
                assert bd['status'] == 'review'
                assert bd['auto_committed'] is False
                assert bd['payload']['timezone_confirmed'] is False
                issues_by_sid = {d['source_id']: d['dst_issue'] for d in bd['payload']['dst_issues']}
                assert issues_by_sid == {'dst-gap': 'nonexistent', 'dst-amb': 'ambiguous'}
                assert client.post(f"/api/batches/{bd['id']}/commit", json={'version': bd['version'], 'mode': 'ledger'}).status_code == 422

                # Explicit offset resolution clears DST block cleanly
                fixed_rows = [
                    {**bd['payload']['rows'][0], 'occurred_at': '2026-03-08T01:30:00-05:00'},
                    {**bd['payload']['rows'][1], 'occurred_at': '2026-11-01T01:30:00-04:00'},
                ]
                r_fix = client.put(
                    f"/api/batches/{bd['id']}",
                    json={
                        'version': bd['version'], 'rows': fixed_rows,
                        'timezone_mode': 'auto',
                        'timezone_confirmed': True,
                        'mode': 'ledger',
                    },
                )
                assert r_fix.status_code == 200, r_fix.text
                bf = r_fix.json()
                assert bf['payload']['dst_issues'] == []
                assert bf['payload']['issues'] == []
                assert bf['preview']['cash'] == '30'
                r_fc = client.post(f"/api/batches/{bd['id']}/commit", json={'version': bf['version'], 'mode': 'ledger'})
                assert r_fc.status_code == 200
                with app_db.Session() as s:
                    evs = {e.source_id: e for e in s.scalars(select(app_db.Event).where(app_db.Event.batch_id == bd['id']))}
                    assert evs['dst-amb'].occurred_at.astimezone(timezone.utc) == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)


def test_b0_moomoo_conflict_fx_and_mixed_est_edt():
    # 1. Mixed winter/summer Moomoo Financial Inc. -> per-row EST (-05:00) & EDT (-04:00)!
    pages_mix = _moomoo_pages_custom(
        entity='Moomoo Financial Inc.',
        trades=[
            ('AAA', '2026/01/15', '10:30:00', '1', '10.00', '10.00'),
            ('BBB', '2026/07/15', '10:30:00', '1', '20.00', '20.00'),
        ],
    )
    res_mix = mmp.parse_moomoo_english_statement_pages(pages_mix, account_currency='USD')
    assert res_mix['timezone_confirmed'] is True
    assert res_mix['timezone_iana'] == 'America/New_York'
    assert res_mix['rows'][0]['occurred_at'] == '2026-01-15T10:30:00-05:00'
    assert res_mix['rows'][1]['occurred_at'] == '2026-07-15T10:30:00-04:00'
    assert res_mix['rows'][0]['evidence']['has_explicit_tz'] is False
    assert res_mix['rows'][0]['evidence']['raw_occurred_at'] == '2026/01/15 10:30:00'

    # 2. Conflicting entity vs trade hours -> blocked!
    pages_conf = _moomoo_pages_custom(
        entity='Moomoo Securities Malaysia',
        base_cur='MYR',
        trades=[
            ('AAA', '2026/10/06', '10:30:00', '1', '10.00', '10.00'),
            ('BBB', '2026/10/07', '14:00:00', '1', '20.00', '20.00'),
        ],
    )
    res_conf = mmp.parse_moomoo_english_statement_pages(pages_conf, account_currency='USD')
    assert res_conf['requires_timezone_confirm'] is True
    assert res_conf['statement_summary']['timezone_detection']['confidence'] == 'conflict'
    assert app_main._check_auto_commit_eligibility(res_conf, eff_mode='record_only', manual_override=False) is not None

    # 3. FX exchange + unbalanced cash -> blocked!
    pages_fx = _moomoo_pages_custom(
        entity='Moomoo Securities Malaysia',
        base_cur='MYR',
        trades=[('AAA', '2026/10/06', '22:30:00', '1', '10.00', '10.00')],
        include_cash=True,
        cash_end='999.00',
        has_fx=True,
    )
    res_fx = mmp.parse_moomoo_english_statement_pages(pages_fx, account_currency='USD')
    assert res_fx['reconciled'] is False
    assert res_fx['cash_changes']['has_fx_exchange'] is True
    assert app_main._check_auto_commit_eligibility(res_fx, eff_mode='ledger', manual_override=True) is not None
    assert app_main._check_auto_commit_eligibility(res_fx, eff_mode='record_only', manual_override=True) is not None


def test_b0_auto_commit_rollback_and_retract_reimport(tmp_path: Path):
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_retract'
        tok = app_db.request_owner.set(owner)
        try:
            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                patch.object(ij, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                buy_only = [{
                    'source_id': 'rb-buy-1', 'occurred_at': '2026-10-06T22:00:00-04:00',
                    'kind': 'BUY', 'symbol': 'TSLA', 'currency': 'USD',
                    'quantity': '1', 'price': '200', 'fee': '1', 'fee_currency': 'USD',
                }]
                # 1. Auto-commit failure in ledger mode (negative cash) MUST roll back cleanly!
                r_fail = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'moomoo', 'currency': 'USD',
                        'sync_parse': 'true', 'auto_commit': 'true', 'commit_mode': 'ledger',
                    },
                    files={'file': ('buy_only.csv', _csv_bytes(buy_only), 'text/csv')},
                )
                assert r_fail.status_code == 200, r_fail.text
                bf = r_fail.json()
                assert bf['status'] == 'review'
                assert bf['auto_committed'] is False
                assert '现金' in (bf.get('auto_commit_skipped_reason') or '')
                with app_db.Session() as s:
                    assert list(s.scalars(select(app_db.Event))) == []

                # 2. Commit record_only -> duplicate upload returns same committed batch
                r_ro = client.post(f"/api/batches/{bf['id']}/commit", json={'version': bf['version'], 'mode': 'record_only'})
                assert r_ro.status_code == 200, r_ro.text
                r_dup = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'moomoo', 'currency': 'USD',
                        'sync_parse': 'true', 'auto_commit': 'true', 'commit_mode': 'record_only',
                    },
                    files={'file': ('buy_only.csv', _csv_bytes(buy_only), 'text/csv')},
                )
                assert r_dup.status_code == 200
                assert r_dup.json()['id'] == bf['id']
                assert r_dup.json()['auto_committed'] is False

                # 3. Retract -> pos_actions reverted -> re-upload exact same file creates new batch & re-commits cleanly!
                r_ret = client.post(f"/api/batches/{bf['id']}/retract", json={'version': bf['version'] + 1})
                assert r_ret.status_code == 200, r_ret.text
                assert r_ret.json()['reverted_actions'] == 1

                r_reimp = client.post(
                    '/api/import-source',
                    data={
                        'platform': 'moomoo', 'currency': 'USD',
                        'sync_parse': 'true', 'auto_commit': 'true', 'commit_mode': 'record_only',
                    },
                    files={'file': ('buy_only.csv', _csv_bytes(buy_only), 'text/csv')},
                )
                assert r_reimp.status_code == 200, r_reimp.text
                br = r_reimp.json()
                assert br['id'] != bf['id']
                assert br['status'] == 'committed'
                assert br['auto_committed'] is True
                with app_db.Session() as s:
                    acts = load_position_actions(s, owner)
                    active_acts = [a for a in acts if not a.get('reverted')]
                    reverted_acts = [a for a in acts if a.get('reverted')]
                    assert len(active_acts) == 1
                    assert len(reverted_acts) == 1
                    assert active_acts[0]['source_batch_id'] == br['id']
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)


def test_b0_conflict_flag_closing_dst_manual_override_and_tamper_guards(tmp_path: Path):
    from app.statement_detector import infer_row_tz_state

    # 1. Explicit suffix in original text ALWAYS wins over conflicting flags / leftover raw_local_dt
    raw = '2026-12-19T18:15:00Z'
    for flag in (None, False, True):
        r = {'occurred_at': raw, 'evidence': {'raw_occurred_at': raw, 'raw_local_dt': raw[:-1], 'has_explicit_tz': flag}}
        assert infer_row_tz_state(r) == (raw, True, None)

    # 2. closing_at DST ambiguity blocks auto-commit & keeps timezone_confirmed=False
    p_close, p_issues, p_dst = app_main._apply_batch_timezone_payload(
        {
            'rows': [],
            'issues': [{'row': 0, 'error': '原始表头缺列'}],
            'closing_at': '2026-11-01T01:10:00+08:00',
            'raw_closing_at': '2026-11-01T01:10:00',
            'closing_has_explicit_tz': False,
        },
        currency='USD',
        tz_spec='America/New_York',
        timezone_confirmed=True,
    )
    assert not p_close.get('timezone_confirmed')
    assert p_close.get('requires_timezone_confirm') is True
    assert any(d['source_id'] == '__closing_at__' and d['dst_issue'] == 'ambiguous' for d in p_dst)
    # Pre-existing non-timezone parse error MUST be preserved!
    assert any('原始表头缺列' in str(i.get('error')) for i in p_issues)

    # 3. manual_override must NOT bypass detector conflict
    assert app_main._check_auto_commit_eligibility(
        {
            'statement_summary': {'timezone_detection': {'confidence': 'conflict'}},
            'timezone_confirmed': True,
        },
        eff_mode='ledger',
        manual_override=True,
    ) is not None

    # 4. closing_at with explicit suffix in raw_closing_at overrides conflicting closing_has_explicit_tz=False
    p_exp_close, _pi2, _pd2 = app_main._apply_batch_timezone_payload(
        {
            'rows': [],
            'closing_at': '2026-11-01T01:10:00Z',
            'raw_closing_at': '2026-11-01T01:10:00Z',
            'closing_has_explicit_tz': False,
        },
        currency='USD',
        tz_spec='America/New_York',
        timezone_confirmed=True,
    )
    assert p_exp_close['closing_has_explicit_tz'] is True
    assert p_exp_close['closing_at'] == '2026-11-01T01:10:00Z'

    # 5. Client tampering of explicit occurred_at OR evidence in PUT /api/batches/{bid} -> 422 preserving version!
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_tamper'
        tok = app_db.request_owner.set(owner)
        try:
            with app_db.Session.begin() as s:
                s.add(app_db.Account(id='acc_tp', owner_id=owner, name='MM', platform='moomoo', currency='USD'))
                s.add(app_db.Batch(
                    id='b_tp', owner_id=owner, account_id='acc_tp', filename='tp.csv',
                    sha256='h_tp', storage_key='tp.csv', status='review', version=1,
                    payload={
                        'rows': [{
                            'source_id': 'tp-1',
                            'occurred_at': '2026-10-06T01:00:00+00:00',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                            'evidence': {'raw_occurred_at': '2026-10-06T01:00:00Z', 'has_explicit_tz': True},
                        }],
                        'closing_at': '2026-11-01T01:10:00+08:00',
                        'raw_closing_at': '2026-11-01T01:10:00',
                        'closing_has_explicit_tz': False,
                    },
                ))
            with (
                patch.object(app_main, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                # Attempt to rewrite explicit UTC instant -> rejected 422, version unchanged!
                r_bad = client.put(
                    '/api/batches/b_tp',
                    json={
                        'version': 1,
                        'rows': [{
                            'source_id': 'tp-1',
                            'occurred_at': '2026-10-06T09:00:00+00:00',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                            'evidence': {'raw_occurred_at': '2026-10-06T09:00:00', 'has_explicit_tz': False},
                        }],
                    },
                )
                assert r_bad.status_code == 422, r_bad.text
                with app_db.Session() as s:
                    assert s.get(app_db.Batch, 'b_tp').version == 1

                # Valid row timestamp + manual_override America/New_York hits closing_at DST ambiguity -> blocked!
                r_cdst = client.put(
                    '/api/batches/b_tp',
                    json={
                        'version': 1,
                        'rows': [{
                            'source_id': 'tp-1',
                            'occurred_at': '2026-10-06T01:00:00+00:00',
                            'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                            'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                        }],
                        'timezone_mode': 'manual_override',
                        'timezone_iana': 'America/New_York',
                        'timezone_confirmed': True,
                    },
                )
                assert r_cdst.status_code == 200, r_cdst.text
                bc = r_cdst.json()
                assert bc['payload']['timezone_confirmed'] is False
                assert bc['payload']['requires_timezone_confirm'] is True
                assert any(d['source_id'] == '__closing_at__' for d in bc['payload']['dst_issues'])
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)


def test_b0_audit_detects_same_day_8h_shift_and_missing_persisted_row(tmp_path: Path):
    import hashlib
    eng, schema, _isolated = _isolated_env()
    try:
        owner = 'owner_b0_aud'
        tok = app_db.request_owner.set(owner)
        try:
            uploads = tmp_path / 'uploads'
            uploads.mkdir(parents=True, exist_ok=True)

            # Synthetic CSV with ONE naive row (no suffix in original file!) and ONE explicit Z row
            raw_csv = _csv_bytes([
                {
                    'source_id': 'aud-naive-8h', 'occurred_at': '2026-10-06T10:00:00',
                    'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                    'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                },
                {
                    'source_id': 'aud-missing-ev', 'occurred_at': '2026-10-06T12:00:00Z',
                    'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                    'quantity': '50', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                },
            ])
            (uploads / 'aud.csv').write_bytes(raw_csv)
            sha = hashlib.sha256(raw_csv).hexdigest()

            with app_db.Session.begin() as s:
                s.add(app_db.Account(id='acc_aud', owner_id=owner, name='MM', platform='moomoo', currency='USD'))
                s.add(app_db.Batch(
                    id='b_aud', owner_id=owner, account_id='acc_aud', filename='aud.csv',
                    sha256=sha, storage_key='aud.csv', status='committed', version=2,
                    payload={
                        'commit_mode': 'ledger',
                        'timezone_confirmed': True,
                        'timezone_iana': 'Asia/Shanghai',
                        'rows': [
                            {
                                # Normalized occurred_at carries +00:00 even though original CSV file was NAIVE!
                                'source_id': 'aud-naive-8h', 'occurred_at': '2026-10-06T10:00:00+00:00',
                                'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                                'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                                'evidence': {'raw_occurred_at': '2026-10-06T10:00:00+00:00', 'has_explicit_tz': True},
                            },
                            {
                                'source_id': 'aud-missing-ev', 'occurred_at': '2026-10-06T12:00:00+00:00',
                                'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                                'quantity': '50', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                                'evidence': {'raw_occurred_at': '2026-10-06T12:00:00Z', 'has_explicit_tz': True},
                            },
                        ],
                    },
                ))
                # Persist aud-naive-8h shifted by +8h (same Beijing day 2026-10-06: 10:00+08=02:00Z vs stored 10:00Z = 18:00+08!)
                s.add(app_db.Event(
                    owner_id=owner, account_id='acc_aud', batch_id='b_aud',
                    source_id='aud-naive-8h',
                    occurred_at=datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc),
                    kind='DEPOSIT', symbol='USD', currency='USD',
                    quantity=D('100'), price=D('1'), fee=D('0'), fee_currency='USD', active=1,
                    evidence={'has_explicit_tz': True},
                ))

            rep = audit_batches(
                db_url=os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}',
                uploads_dir=uploads,
                batch_id='b_aud',
            )
            assert rep['read_only_verified'] is True
            assert rep['mismatch_count'] == 1
            by_sid = {r['source_id']: r for r in rep['batches'][0]['rows']}

            # MUST report original file's naive status (has_explicit_tz=False), NOT DB's normalized True!
            r1 = by_sid['aud-naive-8h']
            assert r1['truth_source'] == 'source_file'
            assert r1['has_explicit_tz'] is False
            assert r1['raw_occurred_at'] == '2026-10-06T10:00:00'
            assert r1['expected_utc'] == '2026-10-06T02:00:00+00:00'
            assert r1['stored_utc'] == '2026-10-06T10:00:00+00:00'
            assert r1['utc_diff_seconds'] == 28800  # +8 hours
            assert r1['verdict'] == 'mismatch_same_day'
            assert r1['is_date_mismatch'] is False

            # Missing committed Event MUST be flagged `unverifiable` (never substitute batch.created_at!)
            r2 = by_sid['aud-missing-ev']
            assert r2['stored_utc'] is None
            assert r2['actual_source'] == 'none'
            assert r2['evidence_sufficient'] is False
            assert r2['verdict'] == 'unverifiable'
            assert '缺失 events/pos_actions' in r2['note']
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _teardown_env(eng, schema)
