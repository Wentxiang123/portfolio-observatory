"""M1a unified bill ingestion & review workbench tests (isolated PG + synthetic data only)."""
from __future__ import annotations

from datetime import datetime, timezone
import io
import os
from pathlib import Path
from unittest.mock import patch
import uuid
import zipfile

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app import main as app_main
from app import trade_import as app_trade_import
from app.ingestion import models as ing_models  # noqa: F401
from app.ingestion import routes as ing_routes
from app.ingestion.platforms import suggest_platforms
from app.ingestion.security import L0Error, resolve_safe_storage_path, validate_and_inspect_upload
from app.ingestion.time_fee import parse_canonical_fee, parse_canonical_timestamp, preserve_raw_symbol
from app.position_events import load_position_actions


def _make_isolated_env(tmp_path: Path):
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_m1a_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    priv = tmp_path / 'private'
    priv.mkdir(parents=True, exist_ok=True)
    return admin_eng, eng, schema, TestSession, priv


def _drop_schema(admin_eng, eng, schema: str) -> None:
    eng.dispose()
    with admin_eng.begin() as c:
        c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
    admin_eng.dispose()


def _make_xlsx_bytes(*, with_macro: bool = False, extra_entries: int = 0) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr('xl/workbook.xml', '<?xml version="1.0"?><workbook/>')
        if with_macro:
            zf.writestr('xl/vbaProject.bin', b'fake-macro-binary')
        for i in range(extra_entries):
            zf.writestr(f'xl/extra_{i}.xml', '<x/>')
    return buf.getvalue()


def test_m1a_security_and_time_fee_primitives(tmp_path: Path):
    # Symbol keeps internal spaces intact
    assert preserve_raw_symbol('  brk  b  ') == 'BRK  B'
    assert preserve_raw_symbol('  brk b  ') == 'BRK B'
    assert preserve_raw_symbol('600519.ss') == '600519.SS'

    # Fee missing != 0
    f_miss = parse_canonical_fee('')
    assert f_miss['fee'] is None and f_miss['fee_missing'] is True and f_miss['fee_source'] == 'missing'
    f_zero = parse_canonical_fee('0')
    assert f_zero['fee'] == 0 and f_zero['fee_missing'] is False and f_zero['fee_source'] == 'raw'
    f_val = parse_canonical_fee('1.25', source_if_present='manual')
    assert str(f_val['fee']) == '1.25' and f_val['fee_missing'] is False and f_val['fee_source'] == 'manual'

    # Explicit timezone immutable
    ts_z = parse_canonical_timestamp('2026-10-06T02:00:00Z', tz_spec='America/New_York')
    assert ts_z['has_explicit_tz'] is True
    assert ts_z['occurred_at_utc'] == datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)
    ts_off = parse_canonical_timestamp('2026-10-06T10:00:00+08:00', tz_spec='UTC')
    assert ts_off['has_explicit_tz'] is True
    assert ts_off['occurred_at_utc'] == datetime(2026, 10, 6, 2, 0, tzinfo=timezone.utc)

    # Date-only NEVER fabricates 15:00
    ts_d = parse_canonical_timestamp('2026-10-06', tz_spec='Asia/Shanghai')
    assert ts_d['time_precision'] == 'date'
    assert ts_d['occurred_at_utc'] is None

    # Path escape guard
    base = tmp_path / 'safe'
    base.mkdir()
    assert resolve_safe_storage_path(base, '../escape.csv') is None
    assert resolve_safe_storage_path(base, str(tmp_path / 'abs.csv')) is None
    assert resolve_safe_storage_path(base, 'ok.csv') == (base / 'ok.csv').resolve()

    # L0 rejections
    for bad_name, bad_blob in [
        ('empty.csv', b''),
        ('bad.exe', b'MZ\x00\x00'),
        ('archive.zip', b'PK\x03\x04test'),
        ('fake.xlsx', b'not-a-zip-file'),
        ('macro.xlsx', _make_xlsx_bytes(with_macro=True)),
        ('corrupt.pdf', b'not-a-pdf'),
        ('bomb_entries.xlsx', _make_xlsx_bytes(extra_entries=505)),
    ]:
        try:
            validate_and_inspect_upload(bad_name, bad_blob)
            raise AssertionError(f'expected L0Error for {bad_name}')
        except L0Error:
            pass

    # Open platform suggestions (alias hints)
    ib_hits = suggest_platforms('IBKR')
    assert any(x['platform_id'] == 'ibkr' for x in ib_hits)
    okx_hits = suggest_platforms('欧易')
    assert any(x['platform_id'] == 'okx' for x in okx_hits)


def test_m1a_alembic_0006_additive_head_and_tables(tmp_path: Path):
    cfg = Config(str(Path(__file__).resolve().parents[1] / 'migrations' / 'alembic.ini'))
    script = ScriptDirectory.from_config(cfg)
    revs = list(script.walk_revisions())
    rev_ids = {r.revision for r in revs}
    assert '0006' in rev_ids
    rev_0006 = script.get_revision('0006')
    assert rev_0006.down_revision == '0005'

    admin_eng, eng, schema, _TestSession, _priv = _make_isolated_env(tmp_path)
    try:
        tables = set(inspect(eng).get_table_names(schema=schema))
        for t in (
            'import_sources',
            'import_parse_versions',
            'import_source_rows',
            'import_commit_groups',
            'import_commit_items',
        ):
            assert t in tables, f'missing M1a table: {t}'
    finally:
        _drop_schema(admin_eng, eng, schema)


def test_m1a_draft_lifecycle_bad_files_zero_accounts_and_dual_account_block(tmp_path: Path):
    admin_eng, eng, schema, TestSession, priv = _make_isolated_env(tmp_path)
    owner = 'm1a_owner_draft'
    tok = app_db.request_owner.set(owner)
    try:
        with (
            patch.object(app_main, 'Session', TestSession),
            patch.object(app_main, 'PRIVATE', priv),
            patch.object(app_trade_import, 'Session', TestSession),
            patch.object(ing_routes, 'Session', TestSession),
            patch.object(ing_routes, 'PRIVATE', priv),
            patch('app.local_mode.resolve_local_owner', return_value=owner),
            TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
        ):
            # 1. L0 bad files create ZERO Account / ImportSource / Batch
            r_bad = client.post(
                '/api/ingestion/sources',
                files={'file': ('macro.xlsx', _make_xlsx_bytes(with_macro=True), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')},
            )
            assert r_bad.status_code == 422
            r_bad_leg = client.post(
                '/api/import-source',
                files={'file': ('fake.pdf', b'not-a-pdf', 'application/pdf')},
                data={'platform': 'moomoo', 'currency': 'USD'},
            )
            assert r_bad_leg.status_code == 422
            with TestSession() as s:
                assert len(list(s.scalars(select(app_db.Account).where(app_db.Account.owner_id == owner)))) == 0
                assert len(list(s.scalars(select(ing_models.ImportSource).where(ing_models.ImportSource.owner_id == owner)))) == 0
                assert len(list(s.scalars(select(app_db.Batch).where(app_db.Batch.owner_id == owner)))) == 0

            # 2. Open custom platform > 30 chars -> draft created, zero accounts created, cancel leaves zero writes
            long_plat = 'Synthetic International Custom Broker Platform X'
            assert len(long_plat) > 30
            csv_ok = (
                'external_ref,occurred_at,kind,symbol,currency,quantity,price,fee,fee_currency\n'
                'T-100,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,1,USD\n'
            ).encode('utf-8')
            r_draft = client.post(
                '/api/ingestion/sources',
                files={'file': ('custom_broker.csv', csv_ok, 'text/csv')},
                data={'platform_hint': long_plat, 'currency_hint': 'USD'},
            )
            assert r_draft.status_code == 200, r_draft.text
            draft = r_draft.json()
            assert draft['platform_display'] == long_plat
            assert draft['status'] == 'blocked'  # unbound account
            with TestSession() as s:
                assert len(list(s.scalars(select(app_db.Account).where(app_db.Account.owner_id == owner)))) == 0

            # Legacy platform >30 chars refused cleanly on explicit create (no silent truncation!)
            r_rev_long = client.put(
                f'/api/ingestion/sources/{draft["id"]}/review',
                json={'new_account_spec': {'name': 'Long', 'platform': long_plat, 'currency': 'USD', 'confirm_create': True}},
            )
            assert r_rev_long.status_code == 200
            rev_long = r_rev_long.json()
            r_com_long = client.post(
                f'/api/ingestion/sources/{draft["id"]}/commit',
                json={
                    'version_no': rev_long['latest_version_no'],
                    'preview_digest': rev_long['preview_digest'],
                    'idempotency_key': 'idem_long_plat_1',
                    'mode': 'record_only',
                },
            )
            assert r_com_long.status_code == 422
            assert '30' in r_com_long.json()['detail']

            r_cancel = client.post(f'/api/ingestion/sources/{draft["id"]}/cancel', json={})
            assert r_cancel.status_code == 200
            assert r_cancel.json()['status'] == 'cancelled'
            with TestSession() as s:
                assert len(list(s.scalars(select(app_db.Account).where(app_db.Account.owner_id == owner)))) == 0
                assert len(list(s.scalars(select(app_db.Batch).where(app_db.Batch.owner_id == owner)))) == 0
                assert len(load_position_actions(s, owner)) == 0

            # 3. Dual accounts with same platform + currency -> BOTH ingestion & legacy refuse guessing!
            with TestSession.begin() as s:
                s.add(app_db.Account(id='mm_1', owner_id=owner, name='moomoo 主户', platform='moomoo', currency='USD'))
                s.add(app_db.Account(id='mm_2', owner_id=owner, name='moomoo 子户', platform='moomoo', currency='USD'))

            r_dup_acct = client.post(
                '/api/ingestion/sources',
                files={'file': ('dual.csv', csv_ok, 'text/csv')},
                data={'platform_hint': 'moomoo', 'currency_hint': 'USD'},
            )
            assert r_dup_acct.status_code == 200
            d2 = r_dup_acct.json()
            assert any(b['code'] == 'account_ambiguous' for b in d2['hard_blocks'])
            assert len(d2['account_candidates']) == 2

            r_leg_409 = client.post(
                '/api/import-source',
                files={'file': ('dual.csv', csv_ok, 'text/csv')},
                data={'platform': 'moomoo', 'currency': 'USD'},
            )
            assert r_leg_409.status_code == 409
    finally:
        if tok is not None:
            app_db.request_owner.reset(tok)
        _drop_schema(admin_eng, eng, schema)


def test_m1a_combined_rules_commit_idempotency_trace_retract_and_isolation(tmp_path: Path):
    admin_eng, eng, schema, TestSession, priv = _make_isolated_env(tmp_path)
    owner_a = 'm1a_owner_a'
    owner_b = 'm1a_owner_b'
    tok = None
    try:
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acct_usd', owner_id=owner_a, name='Synthetic USD', platform='IBKR', currency='USD'))
            s.add(app_db.Account(id='acct_b', owner_id=owner_b, name='Other User', platform='IBKR', currency='USD'))
        tok = app_db.request_owner.set(owner_a)

        with (
            patch.object(app_main, 'Session', TestSession),
            patch.object(app_main, 'PRIVATE', priv),
            patch.object(app_trade_import, 'Session', TestSession),
            patch.object(ing_routes, 'Session', TestSession),
            patch.object(ing_routes, 'PRIVATE', priv),
            patch('app.local_mode.resolve_local_owner', return_value=owner_a),
            TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
        ):
            # Combined synthetic CSV:
            # - 2 same-minute same-amount BUY trades with DIFFERENT external_ref (BOTH must be kept!)
            # - 1 subtotal row -> verification (excluded from cash/trades)
            # - 1 equivalent row -> excluded
            # - 1 trade with missing fee (fee_missing=True, NOT 0!)
            # - 1 date-only row (must block without fabricating 15:00!)
            # - 1 single-leg incomplete FX pair (must block!)
            combined_csv = (
                'external_ref,occurred_at,kind,symbol,currency,quantity,price,gross_amount,fee,fee_currency,row_type,fx_pair_id\n'
                'REF-1,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,1,USD,,\n'
                'REF-2,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,,USD,,\n'
                ',,TOTAL,TOTAL,USD,2,,400,1,USD,subtotal,\n'
                ',,BUY,AAPL,MYR,,,1780,,,equivalent,\n'
                'REF-D,2026-10-07,BUY,MSFT,USD,1,400,400,1,USD,,\n'
                'REF-FX,2026-10-06T11:00:00Z,FX_CONVERT,USD,USD,100,1,100,0,USD,,FX-PAIR-1\n'
            ).encode('utf-8')
            r_up = client.post(
                '/api/ingestion/sources',
                files={'file': ('combined.csv', combined_csv, 'text/csv')},
                data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
            )
            assert r_up.status_code == 200, r_up.text
            d = r_up.json()
            sid = d['id']

            # 4-bucket coverage checks
            assert d['coverage_counts']['trade'] == 4
            assert d['coverage_counts']['verification'] == 1
            assert d['coverage_counts']['excluded'] == 1
            assert d['coverage_counts']['unresolved'] == 0

            block_codes = {b['code'] for b in d['hard_blocks']}
            assert 'date_only_time' in block_codes
            assert 'fx_pair_incomplete' in block_codes

            by_ref = {r['external_ref']: r for r in d['rows'] if r['external_ref']}
            assert by_ref['REF-1']['fee'] == '1' and by_ref['REF-1']['fee_missing'] is False
            assert by_ref['REF-2']['fee'] is None and by_ref['REF-2']['fee_missing'] is True
            assert by_ref['REF-D']['time_precision'] == 'date' and by_ref['REF-D']['occurred_at_utc'] is None

            # Hard block bypass refused!
            r_bypass = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={
                    'version_no': d['latest_version_no'],
                    'preview_digest': d['preview_digest'],
                    'idempotency_key': 'idem_bypass',
                    'mode': 'record_only',
                },
            )
            assert r_bypass.status_code == 422

            # Manual edit preserves raw evidence; exclude REF-D & REF-FX, bind acct_usd, keep REF-2 fee missing
            row_d_idx = by_ref['REF-D']['row_index']
            row_fx_idx = by_ref['REF-FX']['row_index']
            r_rev = client.put(
                f'/api/ingestion/sources/{sid}/review',
                json={
                    'selected_account_id': 'acct_usd',
                    'selected_mode': 'position_action',
                    'row_edits': [
                        {'row_index': row_d_idx, 'included': False, 'reason': '纯日期先排除'},
                        {'row_index': row_fx_idx, 'included': False, 'reason': '单腿换汇先排除'},
                    ],
                },
            )
            assert r_rev.status_code == 200, r_rev.text
            rev = r_rev.json()
            assert rev['hard_blocks'] == []
            assert len(rev['manual_edits']) == 2
            assert rev['balance_checks']['status'] == 'unverifiable'
            assert rev['balance_checks']['reconciled'] is False

            # Stale preview_digest / version_no refused with 409 Conflict!
            r_stale_ver = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={'version_no': d['latest_version_no'], 'preview_digest': d['preview_digest'], 'idempotency_key': 'idem_stale_v'},
            )
            assert r_stale_ver.status_code == 409
            r_stale_dig = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={'version_no': rev['latest_version_no'], 'preview_digest': 'sha256:000000000000', 'idempotency_key': 'idem_stale_d'},
            )
            assert r_stale_dig.status_code == 409

            # position_action refuses committing missing fee (REF-2)!
            r_pa_miss = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={
                    'version_no': rev['latest_version_no'],
                    'preview_digest': rev['preview_digest'],
                    'idempotency_key': 'idem_pa_miss',
                    'mode': 'position_action',
                },
            )
            assert r_pa_miss.status_code == 422
            assert '费用缺失' in r_pa_miss.json()['detail']

            # Switch to record_only: BOTH REF-1 and REF-2 commit, REF-2 retains fee=None & fee_missing=True!
            r_ro_rev = client.put(
                f'/api/ingestion/sources/{sid}/review',
                json={'selected_mode': 'record_only'},
            )
            assert r_ro_rev.status_code == 200
            rev_ro = r_ro_rev.json()

            r_ok = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={
                    'version_no': rev_ro['latest_version_no'],
                    'preview_digest': rev_ro['preview_digest'],
                    'idempotency_key': 'idem_ro_ok_1',
                    'mode': 'record_only',
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            com = r_ok.json()
            assert com['committed_count'] == 2
            assert com['already_committed'] is False

            # Repeat commit with same idempotency key is strictly idempotent
            r_ok2 = client.post(
                f'/api/ingestion/sources/{sid}/commit',
                json={
                    'version_no': rev_ro['latest_version_no'],
                    'preview_digest': rev_ro['preview_digest'],
                    'idempotency_key': 'idem_ro_ok_1',
                    'mode': 'record_only',
                },
            )
            assert r_ok2.status_code == 200
            assert r_ok2.json()['already_committed'] is True
            assert r_ok2.json()['commit_group_id'] == com['commit_group_id']

            with TestSession() as s:
                acts = load_position_actions(s, owner_a)
                assert len(acts) == 2
                by_ext = {a['external_ref']: a for a in acts}
                assert by_ext['REF-1']['fee'] == '1' and by_ext['REF-1']['fee_missing'] is False
                assert by_ext['REF-2']['fee'] is None and by_ext['REF-2']['fee_missing'] is True

            # Trace API links legacy batch back to M1a source
            r_trace = client.get(f'/api/ingestion/trace/batch/{com["batch_id"]}')
            assert r_trace.status_code == 200
            assert r_trace.json()['linked'] is True
            assert r_trace.json()['source_id'] == sid

            # Owner isolation: owner_b cannot view owner_a's source
            tok_b = app_db.request_owner.set(owner_b)
            try:
                with patch('app.local_mode.resolve_local_owner', return_value=owner_b):
                    assert client.get(f'/api/ingestion/sources/{sid}').status_code == 404
            finally:
                app_db.request_owner.reset(tok_b)

            # Atomic retract -> marks actions reverted, source retracted, allows clean re-import
            r_ret = client.post(f'/api/ingestion/commit-groups/{com["commit_group_id"]}/retract', json={})
            assert r_ret.status_code == 200
            assert r_ret.json()['status'] == 'retracted'
            with TestSession() as s:
                acts_after = load_position_actions(s, owner_a)
                assert all(a.get('reverted') for a in acts_after)

            # Re-uploading same file after retract creates a fresh draft cleanly
            r_reup = client.post(
                '/api/ingestion/sources',
                files={'file': ('combined.csv', combined_csv, 'text/csv')},
                data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
            )
            assert r_reup.status_code == 200
            assert r_reup.json()['id'] != sid
            assert r_reup.json()['reused_existing'] is False
    finally:
        if tok is not None:
            app_db.request_owner.reset(tok)
        _drop_schema(admin_eng, eng, schema)


def test_m1a_legacy_trade_import_date_only_missing_fee_and_dedup(tmp_path: Path):
    admin_eng, eng, schema, TestSession, priv = _make_isolated_env(tmp_path)
    owner = 'm1a_owner_legacy_imp'
    tok = app_db.request_owner.set(owner)
    try:
        with (
            patch.object(app_main, 'Session', TestSession),
            patch.object(app_main, 'PRIVATE', priv),
            patch.object(app_trade_import, 'Session', TestSession),
            patch('app.local_mode.resolve_local_owner', return_value=owner),
            TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
        ):
            csv_blob = (
                '交易时间,标的代码,方向,数量,成交价,手续费,币种,订单号\n'
                '2026-10-06 10:00:00,AAPL,买入,1,200,1,USD,ORD-A\n'
                '2026-10-06 10:00:00,AAPL,买入,1,200,,USD,ORD-B\n'
                '2026-10-07,MSFT,买入,1,400,1,USD,ORD-D\n'
                '2026-10-08 10:00:00,NVDA,买入,1,120,0,USD,\n'
                '2026-10-08 10:00:00,NVDA,买入,1,120,0,USD,\n'
            ).encode('utf-8')
            r_prev = client.post(
                '/api/position-actions/import/preview',
                files={'file': ('legacy_imp.csv', csv_blob, 'text/csv')},
                data={'default_currency': 'USD'},
            )
            assert r_prev.status_code == 200, r_prev.text
            rows = r_prev.json()['rows']
            by_ref = {r['external_ref']: r for r in rows if r['external_ref']}

            # Two same-minute same-amount trades with different external_ref BOTH selected!
            assert by_ref['ORD-A']['selected'] is True
            assert by_ref['ORD-B']['selected'] is True
            assert by_ref['ORD-B']['fee'] is None and by_ref['ORD-B']['fee_missing'] is True

            # Date-only row does NOT fabricate 15:00!
            assert by_ref['ORD-D']['time_precision'] == 'date'
            assert by_ref['ORD-D']['occurred_at'] is None
            assert by_ref['ORD-D']['status'] == 'error'

            # Missing external_ref -> suspected_duplicate hint ONLY (NOT auto-skipped!)
            nvda_rows = [r for r in rows if r['symbol'] == 'NVDA']
            assert len(nvda_rows) == 2
            assert all(r['selected'] is True for r in nvda_rows)
            assert any(r['suspected_duplicate'] is True for r in nvda_rows)

            # Commit apply_to_holdings=True rejects missing fee!
            r_com_err = client.post(
                '/api/position-actions/import/commit',
                json={
                    'file_name': 'legacy_imp.csv',
                    'apply_to_holdings': True,
                    'items': [{
                        'row_no': 2,
                        'currency': 'USD',
                        'symbol': 'AAPL',
                        'asset_type': 'stock',
                        'market': 'US',
                        'action_type': 'buy_external',
                        'occurred_at': '2026-10-06T10:00:00+08:00',
                        'quantity': '1',
                        'price': '200',
                        'fee': None,
                        'fee_missing': True,
                        'external_ref': 'ORD-B',
                    }],
                },
            )
            assert r_com_err.status_code == 422

            # Commit apply_to_holdings=False preserves fee=None, fee_missing=True, external_flow=None!
            r_com_ro = client.post(
                '/api/position-actions/import/commit',
                json={
                    'file_name': 'legacy_imp.csv',
                    'apply_to_holdings': False,
                    'items': [{
                        'row_no': 2,
                        'currency': 'USD',
                        'symbol': 'AAPL',
                        'asset_type': 'stock',
                        'market': 'US',
                        'action_type': 'buy_external',
                        'occurred_at': '2026-10-06T10:00:00+08:00',
                        'quantity': '1',
                        'price': '200',
                        'fee': None,
                        'fee_missing': True,
                        'external_ref': 'ORD-B',
                    }],
                },
            )
            assert r_com_ro.status_code == 200, r_com_ro.text
            with TestSession() as s:
                acts = load_position_actions(s, owner)
                assert len(acts) == 1
                assert acts[0]['fee'] is None
                assert acts[0]['fee_missing'] is True
                assert acts[0]['external_flow'] is None
                assert acts[0]['external_flow_incomplete'] is True
    finally:
        if tok is not None:
            app_db.request_owner.reset(tok)
        _drop_schema(admin_eng, eng, schema)
