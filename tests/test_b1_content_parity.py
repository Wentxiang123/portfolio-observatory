"""B1 Content-level v3 parity fault-injection & read-only snapshot test suite.

Covers every exit criterion in `docs/下一阶段架构与产品演进方案_20261221.md` §3.2:
- Clean full baseline across ALL A4.1-A4.6 domains -> `'pass'`, `read_only_verified=True`.
- Single asset curve `pnl + 100` -> `'diff'` pinpointing asset/date/ts/delta=100.
- Main curve point `by_currency` cleared to `{}` -> `'diff'` pinpointing missing currency/fields.
- All positive `fx_rates` doubled (x2) -> `'diff'` pinpointing snapshot/currency/delta.
- Delete one main curve point -> `'diff'` pinpointing date/ts `missing_in_v3`.
- Equal-and-opposite offsetting (`+100` / `-100` on curves & `+50` / `-50` on daily_pnl) -> `'diff'`.
- Cross-day swap on `daily_pnl` -> `'diff'` pinpointing both dates.
- Missing (`None`) vs Zero (`0`) distinguished on `position_baselines.profit`.
- Retracted ledger event status mismatch -> `'diff'`.
- No DCA -> with DCA plan & execution (plus `action_id` mismatch) -> `'diff'`.
- Deleted fund proxy mapping -> `'diff'`.
- `curve_version` / `latest_seq` unaligned -> `'diff'` (`kind='version_unaligned'`).
- Missing table -> `'unverified'` (`ok=False`, NEVER false `'pass'`).
- Strict owner isolation (`owner_a` pass while `owner_b` diff).
- Idempotency, rollback safety, zero business-data writes, tracker state, API endpoint compatibility.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D
import json
import os
from pathlib import Path
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app import main as app_main
from app import v3_models as m
from app import v3_parity as vp
from app import v3_parity_tracker as vpt
from app import v3_relational as v3r


def _make_isolated_engine():
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_b1_' + uuid.uuid4().hex[:10]
    with eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    db_url = os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}'
    iso_eng = create_engine(db_url)
    app_db.Base.metadata.create_all(iso_eng)
    return eng, iso_eng, schema, db_url


def _drop_isolated(eng, iso_eng, schema: str) -> None:
    iso_eng.dispose()
    with eng.begin() as c:
        c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
    eng.dispose()


def _seed_full_baseline(SessionLocal, owner: str, tmp_path: Path):
    d1 = date(2026, 12, 19)
    d2 = date(2026, 12, 20)
    t_now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    fx1 = {'rates': {'USD': '1', 'CNY': '7.2', 'MYR': '4.5'}, 'as_of_date': '2026-12-19', 'source': 'test'}
    fx2 = {'rates': {'USD': '1', 'CNY': '7.25', 'MYR': '4.52'}, 'as_of_date': '2026-12-20', 'source': 'test'}

    bdir = tmp_path / 'backups'
    b1 = bdir / 'backup_b1_sample'
    b1.mkdir(parents=True, exist_ok=True)
    m_bytes = json.dumps({
        'app_version': '2.0.0',
        'created_at_utc': '2026-12-20T08:00:00+00:00',
        'database': {'alembic_revision': '0005'},
        'metrics': {'total_bytes': 12345, 'file_count': 3},
    }).encode('utf-8')
    (b1 / 'manifest.json').write_bytes(m_bytes)
    import hashlib as _hl
    m_sha = _hl.sha256(m_bytes).hexdigest()
    (b1 / 'manifest.sha256').write_text(f'{m_sha}  manifest.json\n', encoding='ascii')

    with SessionLocal.begin() as s:
        s.add(app_db.Account(id=f'acc_{owner}', owner_id=owner, name='MM', platform='moomoo', currency='USD'))
        s.add(app_db.Batch(
            id=f'b_{owner}', owner_id=owner, account_id=f'acc_{owner}',
            filename='b1.csv', sha256='h_' + owner, storage_key='b1.csv', status='committed',
        ))
        s.flush()
        s.add(app_db.Event(
            id=f'ev_{owner}_1', owner_id=owner, account_id=f'acc_{owner}', batch_id=f'b_{owner}',
            source_id='s1', occurred_at=t_now, kind='BUY', symbol='AAPL', currency='USD',
            quantity=D('2'), price=D('100'), fee=D('1'), fee_currency='USD', active=1,
        ))
        s.add(app_db.ManualSnapshot(
            id=f'ms_{owner}_1', owner_id=owner, account_id=f'acc_{owner}', symbol='MSFT',
            value=D('500'), profit=None, cost=D('480'), quantity=D('1'),
            profit_kind='holding', asset_type='stock', market='US', market_symbol='MSFT',
            note='', archived=False, as_of=t_now,
        ))
        s.add(app_db.Job(id=f'job_{owner}_1', batch_id=f'b_{owner}', status='done', attempts=1))
        s.add(app_db.Setting(key=f'portfolio_cash:{owner}', value={'USD': '1000', 'CNY': '200'}))
        s.add(app_db.Setting(key=f'pos_actions:{owner}', value={'items': [
            {
                'id': f'pa_{owner}_1', 'account_id': f'acc_{owner}', 'action_type': 'buy_external',
                'dca_plan_id': f'dp_{owner}_1', 'symbol': '007466', 'currency': 'CNY',
                'quantity': '100', 'price': '1.5', 'amount': '150', 'fee': '0.2', 'fee_currency': 'CNY',
                'occurred_at': '2026-12-20T15:00:00+08:00', 'reverted': False,
            },
        ]}))
        s.add(app_db.Setting(key=f'dca_plans:{owner}', value={'items': [
            {'id': f'dp_{owner}_1', 'symbol': '007466', 'currency': 'CNY', 'amount': '150', 'enabled': True},
        ]}))
        s.add(app_db.Setting(key=f'dca_execs:{owner}', value={'items': [
            {
                'id': f'de_{owner}_1', 'plan_id': f'dp_{owner}_1', 'action_id': f'pa_{owner}_1',
                'symbol': '007466', 'currency': 'CNY', 'status': 'confirmed',
                'amount': '150', 'confirmed_quantity': '100', 'confirmed_price': '1.5',
            },
        ]}))
        s.add(app_db.Setting(key=f'fund_proxy:{owner}', value={'items': {
            '007466': {'proxy_symbol': '512890.SS', 'ratio': '0.95', 'label': '红利', 'enabled': True},
        }}))
        s.add(app_db.Setting(key=f'fx_hist:{owner}:2026-12-19', value=fx1))
        s.add(app_db.Setting(key=f'fx_hist:{owner}:2026-12-20', value=fx2))
        s.add(app_db.Setting(key=f'portfolio_live:{owner}:2026-12-20', value={
            'curve_version': 2,
            'latest_seq': 12,
            'fx_open': fx1,
            'fx_close': fx2,
            'fx_dict': {'r1': fx2},
            'points': [
                {'ts': 1700000100, 'seq': 10, 'fx_ref': 'r1', 'by_currency': {'USD': {'pnl': '10', 'val': '200'}, 'CNY': {'pnl': '5', 'val': '150'}}, 'marker': None, 'backfilled': False},
                {'ts': 1700000200, 'seq': 11, 'fx_ref': 'r1', 'by_currency': {'USD': {'pnl': '20', 'val': '210'}, 'CNY': {'pnl': '8', 'val': '153'}}, 'marker': {'kind': 'trade'}, 'backfilled': True},
                {'ts': 1700000300, 'seq': 12, 'fx_ref': 'r1', 'by_currency': {'USD': {'pnl': '25', 'val': '215'}, 'CNY': {'pnl': '10', 'val': '155'}}, 'marker': None, 'backfilled': False},
            ],
        }))
        s.add(app_db.Setting(key=f'livepnl_assets:{owner}:2026-12-20', value={
            'assets': {
                'stock:US:USD:AAPL': {
                    'symbol': 'AAPL', 'currency': 'USD',
                    'points': [
                        {'ts': 1700000100, 'val': '200', 'pnl': '10', 'is_trade': False, 'backfilled': False},
                        {'ts': 1700000200, 'val': '210', 'pnl': '20', 'is_trade': True, 'backfilled': False},
                    ],
                },
            },
        }))
        s.add(app_db.Setting(key=f'pnlcal:{owner}:USD:2026-12-19', value={
            'opening_total': '1000', 'closing_total': '1050', 'net_flow': '0', 'net_pnl': '50',
            'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'pnl': '50', 'close_val': '1050'}],
        }))
        s.add(app_db.Setting(key=f'pnlcal:{owner}:USD:2026-12-20', value={
            'opening_total': '1050', 'closing_total': '1075', 'net_flow': '0', 'net_pnl': '25',
            'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'pnl': '25', 'close_val': '1075'}],
        }))
    with SessionLocal.begin() as s:
        v3r.backfill_all_v3_tables(s, owner_filter=owner, include_backups_dir=bdir)
        s.flush()
    # Backfill job_runs explicitly since owner_filter skips jobs in backfill_all_v3_tables
    with SessionLocal.begin() as s:
        jr = s.get(app_db.Job, f'job_{owner}_1')
        v3r.sync_job_run_v3(s, jr)
    return d1, d2, bdir


def test_b1_clean_baseline_and_all_fault_injections(tmp_path: Path):
    eng, iso_eng, schema, _db_url = _make_isolated_engine()
    try:
        SessionLocal = sessionmaker(iso_eng, expire_on_commit=False)
        owner = 'b1_main'
        _d1, _d2, bdir = _seed_full_baseline(SessionLocal, owner, tmp_path)

        # 0. Clean baseline via strict REPEATABLE READ READ ONLY snapshot -> PASS & idempotent!
        p0 = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert p0['ok'] is True, p0
        assert p0['status'] == 'pass'
        assert p0['read_only_verified'] is True
        assert p0['total_diff_count'] == 0
        assert p0['unverified_domains'] == []
        assert p0['unsupported_fields']

        p0_repeat = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert p0_repeat['status'] == 'pass'
        assert p0_repeat['digest_summary'] == p0['digest_summary']

        def _fault_check(mutate_fn, expect_domain: str, expect_substring: str = ''):
            with iso_eng.connect() as conn:
                trans = conn.begin()
                try:
                    sess = sessionmaker(bind=conn, expire_on_commit=False)()
                    mutate_fn(sess)
                    sess.flush()
                    res = vp.verify_v3_parity(sess, owner_filter=owner, backups_dir=bdir)
                    assert res['ok'] is False, f'Expected diff for {expect_domain}, got PASS!'
                    assert res['status'] == 'diff', res
                    assert any(d.get('domain') == expect_domain for d in res['diffs']), res['diffs']
                    if expect_substring:
                        blob = json.dumps(res['diffs'], ensure_ascii=False)
                        assert expect_substring in blob, f'Missing {expect_substring!r} in {blob}'
                    return res
                finally:
                    trans.rollback()

        # 1. Single asset curve pnl + 100
        def _f_asset_pnl(s):
            row = s.scalar(select(m.AssetCurvePointRow).where(m.AssetCurvePointRow.ts == 1700000100))
            row.pnl = D(row.pnl) + D('100')
        r1 = _fault_check(_f_asset_pnl, 'asset_curve_points', 'stock:US:USD:AAPL')
        assert any(d.get('delta') == '100' for d in r1['diffs'])

        # 2. Main curve point by_currency cleared to {}
        def _f_empty_bc(s):
            row = s.scalar(select(m.PortfolioCurvePointRow).where(m.PortfolioCurvePointRow.ts == 1700000200))
            row.by_currency = {}
        r2 = _fault_check(_f_empty_bc, 'portfolio_curve_points', 'by_currency.USD')
        assert any(d.get('legacy') != '<missing>' and d.get('v3') == '<missing>' for d in r2['diffs'])

        # 3. Double all positive FX rates
        def _f_fx_double(s):
            for r in s.scalars(select(m.FxRateRow)):
                if D(r.rate) > 0:
                    r.rate = D(r.rate) * D('2')
        r3 = _fault_check(_f_fx_double, 'fx_snapshots', 'CNY')
        assert r3['total_diff_count'] >= 3

        # 4. Delete one main curve point
        def _f_del_pt(s):
            row = s.scalar(select(m.PortfolioCurvePointRow).where(m.PortfolioCurvePointRow.ts == 1700000300))
            s.delete(row)
        _fault_check(_f_del_pt, 'portfolio_curve_points', 'missing_in_v3')

        # 5. Equal-and-opposite offsetting (+100 / -100 on asset curve AND +50 / -50 on daily_pnl)
        def _f_offset(s):
            pts = list(s.scalars(select(m.AssetCurvePointRow).order_by(m.AssetCurvePointRow.ts)))
            pts[0].pnl = D(pts[0].pnl) + D('100')
            pts[1].pnl = D(pts[1].pnl) - D('100')
            dp1 = s.get(m.DailyPnlRow, (owner, 'USD', date(2026, 12, 19)))
            dp2 = s.get(m.DailyPnlRow, (owner, 'USD', date(2026, 12, 20)))
            dp1.net_pnl = D(dp1.net_pnl) + D('50')
            dp2.net_pnl = D(dp2.net_pnl) - D('50')
        r5 = _fault_check(_f_offset, 'asset_curve_points', '100')
        assert r5['domains']['daily_pnl']['diff_count'] == 2

        # 6. Cross-day swap on daily_pnl
        def _f_swap(s):
            dp1 = s.get(m.DailyPnlRow, (owner, 'USD', date(2026, 12, 19)))
            dp2 = s.get(m.DailyPnlRow, (owner, 'USD', date(2026, 12, 20)))
            dp1.net_pnl, dp2.net_pnl = dp2.net_pnl, dp1.net_pnl
        r6 = _fault_check(_f_swap, 'daily_pnl', '2026-12-19')
        assert r6['domains']['daily_pnl']['diff_count'] == 2

        # 7. Missing (None) vs Zero (0) on position_baselines.profit
        def _f_none_vs_zero(s):
            pb = s.get(m.PositionBaselineRow, f'ms_{owner}_1')
            pb.profit = D('0')
        _fault_check(_f_none_vs_zero, 'position_baselines', 'profit')

        # 8. Retracted ledger event status mismatch
        def _f_retract(s):
            ev = s.get(app_db.Event, f'ev_{owner}_1')
            ev.active = 0
        _fault_check(_f_retract, 'ledger_events', 'reverted')

        # 9. No DCA -> with DCA execution + broken action_id link
        def _f_dca_extra(s):
            s.add(m.DcaExecutionRow(
                id='de_ghost', owner_id=owner, plan_id=f'dp_{owner}_1',
                action_id='missing', symbol='007466', currency='CNY', status='pending',
            ))
        _fault_check(_f_dca_extra, 'dca_executions', 'extra_in_v3')

        def _f_dca_link(s):
            de = s.scalar(select(m.DcaExecutionRow).where(m.DcaExecutionRow.owner_id == owner))
            de.action_id = 'wrong_action_id'
        _fault_check(_f_dca_link, 'dca_executions', 'action_id')

        # 10. Delete fund proxy mapping
        def _f_del_proxy(s):
            fp = s.get(m.FundProxyMappingRow, (owner, '007466'))
            s.delete(fp)
        _fault_check(_f_del_proxy, 'fund_proxy_mappings', 'missing_in_v3')

        # 11. curve_version / latest_seq unaligned
        def _f_ver_unaligned(s):
            cd = s.scalar(select(m.PortfolioCurveDayRow).where(m.PortfolioCurveDayRow.owner_id == owner))
            cd.curve_version = 99
            cd.latest_seq = 999
        r11 = _fault_check(_f_ver_unaligned, 'portfolio_curve_days', 'version_unaligned')
        assert r11['domains']['portfolio_curve_days']['diff_count'] == 2

        # 12. backup_records file_count + 1 -> diff!
        def _f_backup_cnt(s):
            br = s.get(m.BackupRecordRow, 'backup_b1_sample')
            br.file_count = int(br.file_count) + 1
        _fault_check(_f_backup_cnt, 'backup_records', 'file_count')

        # 12b. daily_pnl.payload cleared to {} -> diff reporting ONLY field path + sha256 digest (no raw secret leak!)
        def _f_daily_payload_wipe(s):
            dp = s.get(m.DailyPnlRow, (owner, 'USD', date(2026, 12, 20)))
            dp.payload = {}
        r_dpw = _fault_check(_f_daily_payload_wipe, 'daily_pnl', 'payload')
        assert any('sha256:' in str(d.get('legacy')) and 'sha256:' in str(d.get('v3')) for d in r_dpw['diffs'] if d.get('domain') == 'daily_pnl')

        # 12c. transactions.payload tampered -> diff reporting digest only
        def _f_tx_payload(s):
            tx = s.scalar(select(m.TransactionRow).where(m.TransactionRow.owner_id == owner, m.TransactionRow.source_type != 'ledger'))
            tx.payload = {**dict(tx.payload or {}), 'note': 'secret_tampered_value'}
        r_txp = _fault_check(_f_tx_payload, 'pos_actions', 'payload [note]')
        assert 'secret_tampered_value' not in json.dumps(r_txp['diffs'])

        # 12d. ledger_events wrong account_id & wrong asset.effective_at -> diff!
        def _f_tx_acct(s):
            tx = s.scalar(select(m.TransactionRow).where(m.TransactionRow.owner_id == owner, m.TransactionRow.source_type == 'ledger'))
            tx.account_id = 'wrong_acc'
            leg = s.scalar(select(m.TransactionLegRow).where(m.TransactionLegRow.transaction_id == tx.id, m.TransactionLegRow.leg_type == 'asset'))
            leg.effective_at = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        r_acc = _fault_check(_f_tx_acct, 'ledger_events', 'account_id')
        assert any(d.get('field') == 'asset.effective_at' for d in r_acc['diffs'])

        # 12e. Duplicate & unexpected extra transaction_legs -> diff!
        def _f_dup_leg(s):
            tx = s.scalar(select(m.TransactionRow).where(m.TransactionRow.owner_id == owner, m.TransactionRow.source_type == 'ledger'))
            s.add(m.TransactionLegRow(
                id='leg_dup_extra', owner_id=owner, transaction_id=tx.id,
                account_id=tx.account_id, instrument_symbol='USD', leg_type='asset',
                quantity=D('1'), amount=D('1'), currency='USD',
            ))
            s.add(m.TransactionLegRow(
                id='leg_cash_extra', owner_id=owner, transaction_id=tx.id,
                account_id=tx.account_id, instrument_symbol='USD', leg_type='cash',
                quantity=D('1'), amount=D('1'), currency='USD',
            ))
        r_dl = _fault_check(_f_dup_leg, 'ledger_events', 'duplicate_leg')
        assert any(d.get('field') == 'leg:cash' for d in r_dl['diffs'])

        # 12f. DCA & fund_proxy payload tampering -> diff!
        def _f_dca_payload(s):
            dp = s.scalar(select(m.DcaPlanRow).where(m.DcaPlanRow.owner_id == owner))
            dp.payload = {}
        _fault_check(_f_dca_payload, 'dca_plans', 'payload')

        def _f_fp_payload(s):
            fp = s.scalar(select(m.FundProxyMappingRow).where(m.FundProxyMappingRow.owner_id == owner))
            fp.payload = {}
        _fault_check(_f_fp_payload, 'fund_proxy_mappings', 'payload')

        # 12g. Verify incremental check SQL-scopes `Setting` query (never selects full table without WHERE!)
        from sqlalchemy import event as _sa_event
        seen_sql: list[str] = []

        def _capture_sql(_conn, _cursor, statement, _params, _ctx, _many):
            seen_sql.append(statement)

        _sa_event.listen(iso_eng, 'before_cursor_execute', _capture_sql)
        try:
            res_inc_sql = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, target_dates={'2026-12-20'}, scope='incremental', backups_dir=bdir)
            assert res_inc_sql['status'] == 'pass'
        finally:
            _sa_event.remove(iso_eng, 'before_cursor_execute', _capture_sql)
        setting_sqls = [q for q in seen_sql if 'FROM settings' in q]
        assert setting_sqls and all('WHERE' in q for q in setting_sqls), setting_sqls

        # 13. backup_records manifest deleted on disk -> diff!
        def _f_backup_missing_disk(s):
            s.add(m.BackupRecordRow(
                id='backup_ghost_on_disk', app_version='2.0.0', alembic_revision='0005',
                manifest_sha256='c' * 64, total_bytes=1, file_count=1,
            ))
        _fault_check(_f_backup_missing_disk, 'backup_records', 'backup_manifest_missing_on_disk')

        # 14. backups_dir missing/unavailable while DB has rows -> unverified (NEVER false pass!)
        p_nobdir = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=tmp_path / 'nonexistent_backups')
        assert p_nobdir['ok'] is False and p_nobdir['status'] == 'unverified'
        assert 'backup_records' in p_nobdir['unverified_domains']

        # 15. Invalid scope / empty or bad target_dates / empty date with no data -> unverified (NEVER false pass!)
        p_bad_scope = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, scope='bogus')
        assert p_bad_scope['ok'] is False and p_bad_scope['status'] == 'unverified'
        p_empty_inc = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, scope='incremental', target_dates=[])
        assert p_empty_inc['ok'] is False and p_empty_inc['status'] == 'unverified'
        p_bad_date = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, scope='close_day', target_dates=['not-a-date'])
        assert p_bad_date['ok'] is False and p_bad_date['status'] == 'unverified'
        p_no_data_date = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, scope='incremental', target_dates=['2025-01-01'])
        assert p_no_data_date['ok'] is False and p_no_data_date['status'] == 'unverified'
        assert 'date_scope' in p_no_data_date['unverified_domains']

        # 15b. asset_curve_points missing `val`/`pnl` (None) MUST NOT coerce to Decimal(0)!
        def _f_asset_missing_pnl(s):
            st = s.get(app_db.Setting, f'livepnl_assets:{owner}:2026-12-20')
            doc = json.loads(json.dumps(st.value))
            doc['assets']['stock:US:USD:AAPL']['points'][0].pop('pnl', None)
            st.value = doc
            ap = s.scalar(select(m.AssetCurvePointRow).where(m.AssetCurvePointRow.ts == 1700000100))
            ap.pnl = D('0')
        _fault_check(_f_asset_missing_pnl, 'asset_curve_points', 'pnl')

        # 15c. No backups_dir passed while DB has backup_records -> unverified (zero host dir leak!)
        p_none_bdir = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=None)
        assert p_none_bdir['ok'] is False and p_none_bdir['status'] == 'unverified'
        assert 'backup_records' in p_none_bdir['unverified_domains']

        # Confirm after ALL rolled-back faults the DB is STILL 100% clean!
        p_after = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert p_after['status'] == 'pass' and p_after['total_diff_count'] == 0

        # Tracker: `close_day` checks ALL fact domains + day curves/calendar and does NOT overwrite `last_full_success_at`!
        vpt.reset_tracker_state_for_tests()
        inc_res = vpt.run_incremental_check_now(owner, '2026-12-20', engine=iso_eng, is_close_check=False, backups_dir=bdir)
        assert inc_res['status'] == 'pass' and inc_res['scope'] == 'incremental'
        close_res = vpt.run_incremental_check_now(owner, '2026-12-20', engine=iso_eng, is_close_check=True, backups_dir=bdir)
        assert close_res['status'] == 'pass' and close_res['scope'] == 'close_day'
        assert 'ledger_events' in close_res['domains'] and 'backup_records' in close_res['domains']
        mon = vpt.get_parity_monitor_status(owner)
        assert mon['last_incremental_status'] == 'pass'
        assert mon['last_incremental_success_at'] is not None
        assert mon['last_close_status'] == 'pass'
        assert mon['last_close_success_at'] is not None
        assert mon['last_close_check_date'] == '2026-12-20'
        assert mon['last_full_success_at'] is None  # MUST NOT falsely refresh full-range pass!

        # API compatibility check (`GET /api/system/v3-parity` uses strict read-only snapshot + PRIVATE/backups + rejects bad scope/date with 422)
        tok = app_db.request_owner.set(owner)
        try:
            with (
                patch.object(app_main, 'Session', SessionLocal),
                patch.object(app_main, 'PRIVATE', tmp_path),
                TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
                patch('app.local_mode.resolve_local_owner', return_value=owner),
            ):
                resp = client.get('/api/system/v3-parity')
                assert resp.status_code == 200, resp.text
                body = resp.json()
                assert body['ok'] is True
                assert body['status'] == 'pass'
                assert body['read_only_verified'] is True
                assert 'monitor' in body and 'domains' in body

                # Tampered manifest.sha256 caught by real API call!
                orig_sha_txt = (bdir / 'backup_b1_sample' / 'manifest.sha256').read_text(encoding='ascii')
                (bdir / 'backup_b1_sample' / 'manifest.sha256').write_text('f' * 64 + '  manifest.json\n', encoding='ascii')
                try:
                    resp_tamper = client.get('/api/system/v3-parity')
                    assert resp_tamper.status_code == 200
                    assert resp_tamper.json()['status'] == 'diff'
                    assert any(d.get('domain') == 'backup_records' for d in resp_tamper.json()['diffs'])
                finally:
                    (bdir / 'backup_b1_sample' / 'manifest.sha256').write_text(orig_sha_txt, encoding='ascii')

                # Invalid scope / empty date / non-strict ISO dates rejected with 422!
                assert client.get('/api/system/v3-parity?scope=bogus').status_code == 422
                assert client.get('/api/system/v3-parity?scope=incremental').status_code == 422
                assert client.get('/api/system/v3-parity?scope=close_day&date=bad').status_code == 422
                for bad_dt in ('20261220', '2026-W51-7', '2026-02-30', ''):
                    assert client.get(f'/api/system/v3-parity?scope=incremental&date={bad_dt}').status_code == 422, bad_dt
                    assert client.get(f'/api/system/v3-parity?scope=close_day&date={bad_dt}').status_code == 422, bad_dt
                    assert client.get(f'/api/system/v3-parity?scope=full&date={bad_dt}').status_code == 422, bad_dt
                    if bad_dt:
                        p_bad_dt = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, scope='incremental', target_dates=[bad_dt], backups_dir=bdir)
                        assert p_bad_dt['ok'] is False and p_bad_dt['status'] == 'unverified', (bad_dt, p_bad_dt)
                        assert 'target_dates' in p_bad_dt['unverified_domains']

                # `scope=full&date=YYYY-MM-DD` downgrades to `incremental` and MUST NOT update full status/timestamps!
                vpt.reset_tracker_state_for_tests()
                r_down = client.get('/api/system/v3-parity?scope=full&date=2026-12-20')
                assert r_down.status_code == 200, r_down.text
                down_body = r_down.json()
                assert down_body['scope'] == 'incremental'
                assert down_body['status'] == 'pass'
                down_mon = down_body['monitor']
                assert down_mon['last_incremental_status'] == 'pass'
                assert down_mon['last_incremental_success_at'] is not None
                assert down_mon['last_full_status'] == 'unverified'
                assert down_mon['last_full_checked_at'] is None
                assert down_mon['last_full_success_at'] is None
        finally:
            app_db.request_owner.reset(tok)
    finally:
        _drop_isolated(eng, iso_eng, schema)


def test_b1_missing_table_returns_unverified_and_owner_isolation(tmp_path: Path):
    eng, iso_eng, schema, _db_url = _make_isolated_engine()
    try:
        SessionLocal = sessionmaker(iso_eng, expire_on_commit=False)
        _seed_full_baseline(SessionLocal, 'owner_iso_a', tmp_path)
        _seed_full_baseline(SessionLocal, 'owner_iso_b', tmp_path)

        # Corrupt owner_b only -> owner_a MUST stay `'pass'`, owner_b `'diff'`!
        with SessionLocal.begin() as s:
            pb_b = s.get(m.PositionBaselineRow, 'ms_owner_iso_b_1')
            pb_b.value = D('999999')

        pa = vp.run_readonly_v3_parity(iso_eng, owner_filter='owner_iso_a', backups_dir=tmp_path / 'backups')
        pb = vp.run_readonly_v3_parity(iso_eng, owner_filter='owner_iso_b', backups_dir=tmp_path / 'backups')
        assert pa['status'] == 'pass' and pa['ok'] is True
        assert pb['status'] == 'diff' and pb['ok'] is False

        # Drop `dca_plans` table -> MUST return `'unverified'`, `ok=False`, NEVER false `'pass'`!
        with iso_eng.begin() as c:
            c.execute(text('DROP TABLE dca_plans'))
        pu = vp.run_readonly_v3_parity(iso_eng, owner_filter='owner_iso_a', backups_dir=tmp_path / 'backups')
        assert pu['ok'] is False
        assert pu['status'] == 'unverified'
        assert 'dca_plans' in pu['unverified_domains']
        assert pu['domains']['dca_plans']['status'] == 'unverified'
    finally:
        _drop_isolated(eng, iso_eng, schema)


def test_b1_tracker_retry_cap_backoff_non_blocking_and_thread_start_failure():
    vpt.reset_tracker_state_for_tests()

    # 1. Thread-start failure resets `_WORKER_RUNNING` cleanly so future calls aren't stuck!
    class _BrokenThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError('cannot start thread')

    with patch.object(vpt, 'Thread', _BrokenThread):
        ok = vpt.schedule_incremental_parity_check('ow_fail', '2026-12-20', force=True)
        assert ok is False
        assert vpt._WORKER_RUNNING is False
        assert 'thread_start_failed' in (vpt.get_parity_monitor_status('ow_fail')['last_error'] or '')

    # 2. Due-time scheduler: backed-off owner A does NOT block ready owner B, and max retries stops loop!
    vpt.reset_tracker_state_for_tests()
    import time as _time
    vpt._DUE_QUEUE[('ow_backoff', '2026-12-20', 'incremental')] = _time.monotonic() + 30.0
    vpt._DUE_QUEUE[('ow_ready', '2026-12-20', 'incremental')] = _time.monotonic() - 1.0
    picked, wait_s = vpt._next_ready_item()
    assert picked == ('ow_ready', '2026-12-20', 'incremental')
    assert wait_s is None

    # 3. Exhausting MAX_RETRIES_PER_KEY stops retrying and clears retry count
    vpt.reset_tracker_state_for_tests()
    calls = []

    def _always_unverified(owner, day_str, *, engine=None, is_close_check=False, backups_dir=None):
        calls.append((owner, day_str, is_close_check))
        return {'ok': False, 'status': 'unverified', 'scope': 'incremental', 'total_diff_count': 0, 'unverified_domains': ['all']}

    with (
        patch.object(vpt, 'run_incremental_check_now', _always_unverified),
        patch.object(vpt, 'BACKOFF_BASE_SEC', 0.01),
    ):
        assert vpt.schedule_incremental_parity_check('ow_cap', '2026-12-20', force=True) is True
        deadline = _time.monotonic() + 5.0
        while _time.monotonic() < deadline:
            with vpt._COND:
                if not vpt._WORKER_RUNNING and not vpt._DUE_QUEUE:
                    break
            _time.sleep(0.02)
        assert len(calls) == vpt.MAX_RETRIES_PER_KEY + 1  # 1 initial + 3 retries max!
        assert 'max_retries_exceeded' in (vpt.get_parity_monitor_status('ow_cap')['last_error'] or '')
    vpt.reset_tracker_state_for_tests()


def test_b1_tracker_close_day_full_and_cli_explicit_backups_dir(tmp_path: Path, capsys):
    eng, iso_eng, schema, _db_url = _make_isolated_engine()
    vpt.reset_tracker_state_for_tests()
    try:
        SessionLocal = sessionmaker(iso_eng, expire_on_commit=False)
        owner = 'b1_close'
        _d1, _d2, bdir = _seed_full_baseline(SessionLocal, owner, tmp_path)

        # 1. Production `close_day` & `full` default to `PRIVATE / 'backups'` (no caller override)
        with patch.object(vpt, 'PRIVATE', tmp_path):
            r_close = vpt.run_incremental_check_now(owner, '2026-12-20', engine=iso_eng, is_close_check=True)
            assert r_close['ok'] is True, r_close
            assert r_close['status'] == 'pass'
            assert r_close['scope'] == 'close_day'
            assert r_close['read_only_verified'] is True
            st = vpt.get_parity_monitor_status(owner)
            assert st['last_close_status'] == 'pass'
            assert st['last_close_success_at'] is not None
            assert st['last_full_success_at'] is None  # close_day NEVER refreshes full!

            # Tampered manifest -> close_day catches diff
            sha_path = bdir / 'backup_b1_sample' / 'manifest.sha256'
            orig_sha = sha_path.read_text(encoding='ascii')
            sha_path.write_text('0' * 64 + '  manifest.json\n', encoding='ascii')
            try:
                r_tamper = vpt.run_incremental_check_now(owner, '2026-12-20', engine=iso_eng, is_close_check=True)
                assert r_tamper['ok'] is False
                assert r_tamper['status'] == 'diff'
                assert any(d.get('domain') == 'backup_records' for d in r_tamper['diffs'])
            finally:
                sha_path.write_text(orig_sha, encoding='ascii')

            # Missing backups directory -> close_day reports unverified (never false pass)
            missing_private = tmp_path / 'no_backups_here'
            missing_private.mkdir(parents=True, exist_ok=True)
            with patch.object(vpt, 'PRIVATE', missing_private):
                r_miss = vpt.run_incremental_check_now(owner, '2026-12-20', engine=iso_eng, is_close_check=True)
                assert r_miss['ok'] is False
                assert r_miss['status'] == 'unverified'
                assert 'backup_records' in r_miss['unverified_domains']

            # `run_full_check_now` also uses PRIVATE / 'backups' and updates `last_full_success_at`
            r_full = vpt.run_full_check_now(owner, engine=iso_eng)
            assert r_full['ok'] is True, r_full
            assert r_full['status'] == 'pass'
            st2 = vpt.get_parity_monitor_status(owner)
            assert st2['last_full_status'] == 'pass'
            assert st2['last_full_success_at'] is not None

            # Background `_drain_pending_worker` in close_day mode passes `PRIVATE / 'backups'`
            vpt.reset_tracker_state_for_tests()
            import time as _time
            with patch.object(vpt, 'default_engine', iso_eng):
                post_close_dt = datetime(2026, 12, 20, 16, 30, tzinfo=vpt.BJ_TZ)
                assert vpt.schedule_incremental_parity_check(
                    owner, '2026-12-20', force=True, now_bj_override=post_close_dt,
                ) is True
                deadline = _time.monotonic() + 5.0
                while _time.monotonic() < deadline:
                    with vpt._COND:
                        if not vpt._WORKER_RUNNING and not vpt._DUE_QUEUE:
                            break
                    _time.sleep(0.02)
            st3 = vpt.get_parity_monitor_status(owner)
            assert st3['last_close_status'] == 'pass', st3
            assert st3['last_close_check_date'] == '2026-12-20'
            assert st3['last_full_success_at'] is None

        # 2. CLI `scripts/migrate_v3_relational.py --verify-only` uses `run_readonly_v3_parity` + `PRIVATE / 'backups'`
        import importlib.util
        from app import config as app_config
        cli_path = Path(__file__).resolve().parents[1] / 'scripts' / 'migrate_v3_relational.py'
        spec = importlib.util.spec_from_file_location('migrate_v3_relational_cli', cli_path)
        assert spec and spec.loader
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        with (
            patch.object(app_config, 'PRIVATE', tmp_path),
            patch.object(app_db, 'engine', iso_eng),
            patch.object(app_db, 'Session', SessionLocal),
        ):
            rc_v = cli_mod.main(['--verify-only'])
            out_v = json.loads(capsys.readouterr().out)
            assert rc_v == 0, out_v
            assert out_v['ok'] is True
            assert out_v['parity']['read_only_verified'] is True
            assert out_v['parity']['status'] == 'pass'

            rc_a = cli_mod.main(['--apply'])
            out_a = json.loads(capsys.readouterr().out)
            assert rc_a == 0, out_a
            assert out_a['ok'] is True
            assert out_a['parity']['status'] == 'pass'
    finally:
        vpt.reset_tracker_state_for_tests()
        _drop_isolated(eng, iso_eng, schema)


def test_b1_payload_digest_and_diff_paths_edge_cases(tmp_path: Path):
    # 1. Numeric float/Decimal/str diffs must NEVER recurse infinitely (`__dec__` bug regression!)
    assert vp._payload_diff_paths({'fee': 1.2}, {'fee': 1.3}) == ['fee']
    assert vp._payload_diff_paths({'fee': '1.2'}, {'fee': '1.3'}) == ['fee']
    assert vp._payload_diff_paths({'nested': {'amount': 1.25}}, {'nested': {'amount': 1.5}}) == ['nested.amount']
    assert vp._payload_digest({'fee': 1.2}) != vp._payload_digest({'fee': 1.3})
    assert vp._payload_digest({'fee': '1.20'}) == vp._payload_digest({'fee': 1.2})
    assert vp._payload_digest({'fee': '1.20'}) == vp._payload_digest({'fee': D('1.2')})
    assert vp._payload_digest({'fee': None}) != vp._payload_digest({'fee': 0})

    # 2. String identifiers with leading zeros MUST preserve verbatim text (never coerced to int/Decimal!)
    for k in ('symbol', 'code', 'fund_code', 'external_ref', 'account_id', 'custom_tag'):
        assert vp._payload_digest({k: '000001'}) != vp._payload_digest({k: '1'}), k
        assert vp._payload_diff_paths({k: '000001'}, {k: '1'}) == [k], k
    assert vp._diff_json_value({'symbol': '000001'}, {'symbol': '1'}) != []
    assert vp._diff_json_value({'code': '000001'}, {'code': '1'}) != []
    assert vp._diff_json_value({'USD': {'pnl': '10.00', 'val': '200.0'}}, {'USD': {'pnl': 10, 'val': 200}}) == []

    # 3. Escaped internal marker key in user data never collides or recurses
    assert vp._payload_digest({'__v3_dec__': '1.2'}) != vp._payload_digest({'__v3_dec__': '1.3'})
    assert vp._payload_diff_paths({'__v3_dec__': '1.2'}, {'__v3_dec__': '1.3'}) == ['__v3_dec__']

    # 4. End-to-end DB parity check reports `'diff'` (NOT `'unverified'`) for payload float & code changes
    eng, iso_eng, schema, _db_url = _make_isolated_engine()
    try:
        SessionLocal = sessionmaker(iso_eng, expire_on_commit=False)
        owner = 'b1_json'
        _d1, _d2, bdir = _seed_full_baseline(SessionLocal, owner, tmp_path)

        with SessionLocal.begin() as s:
            pa = s.scalar(select(app_db.Setting).where(app_db.Setting.key == f'pos_actions:{owner}'))
            item = dict(pa.value['items'][0])
            # Change fee to float 1.2 and symbol to leading-zero code '000001' identically in legacy + v3
            item['fee'] = 1.2
            item['symbol'] = '000001'
            pa.value = {'items': [item]}
            tx = s.scalar(
                select(m.TransactionRow).where(
                    m.TransactionRow.owner_id == owner,
                    m.TransactionRow.source_type != 'ledger',
                )
            )
            assert tx is not None
            tx.payload = dict(item)
            asset_leg = s.scalar(
                select(m.TransactionLegRow).where(
                    m.TransactionLegRow.transaction_id == tx.id,
                    m.TransactionLegRow.leg_type == 'asset',
                )
            )
            fee_leg = s.scalar(
                select(m.TransactionLegRow).where(
                    m.TransactionLegRow.transaction_id == tx.id,
                    m.TransactionLegRow.leg_type == 'fee',
                )
            )
            assert asset_leg is not None and fee_leg is not None
            asset_leg.instrument_symbol = '000001'
            fee_leg.amount = D('1.2')

        # Baseline with identical float fee 1.2 & leading-zero code '000001' MUST pass cleanly!
        res_base = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert res_base['ok'] is True, res_base
        assert res_base['status'] == 'pass', res_base

        # Mutate ONLY payload['fee']: 1.2 -> 1.3 (must report 'diff', NOT 'unverified' / RecursionError!)
        with SessionLocal.begin() as s:
            tx = s.scalar(
                select(m.TransactionRow).where(
                    m.TransactionRow.owner_id == owner,
                    m.TransactionRow.source_type != 'ledger',
                )
            )
            assert tx is not None
            tx.payload = {**dict(tx.payload or {}), 'fee': 1.3}

        res_fee = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert res_fee['ok'] is False
        assert res_fee['status'] == 'diff', res_fee
        assert any(
            d.get('domain') == 'pos_actions' and d.get('check') == 'pos_actions_payload_mismatch' and 'fee' in str(d.get('field') or '')
            for d in res_fee['diffs']
        ), res_fee['diffs']

        # Restore payload['fee'] = 1.2 and mutate ONLY payload['symbol']: '000001' -> '1'
        with SessionLocal.begin() as s:
            tx = s.scalar(
                select(m.TransactionRow).where(
                    m.TransactionRow.owner_id == owner,
                    m.TransactionRow.source_type != 'ledger',
                )
            )
            assert tx is not None
            tx.payload = {**dict(tx.payload or {}), 'fee': 1.2, 'symbol': '1'}

        res_code = vp.run_readonly_v3_parity(iso_eng, owner_filter=owner, backups_dir=bdir)
        assert res_code['ok'] is False
        assert res_code['status'] == 'diff', res_code
        assert any(
            d.get('domain') == 'pos_actions' and d.get('check') == 'pos_actions_payload_mismatch' and 'symbol' in str(d.get('field') or '')
            for d in res_code['diffs']
        ), res_code['diffs']
    finally:
        _drop_isolated(eng, iso_eng, schema)
