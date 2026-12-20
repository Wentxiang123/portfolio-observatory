"""A0 acceptance tests: unified version source, backup/verify/isolated-restore drill
with mock multi-owner data (never touching daily 55432 or 56329), and P3 main +
independent sub-asset internal-gap self-heal verification.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / 'scripts'
API_DIR = ROOT / 'services' / 'api'
for p in (str(SCRIPTS_DIR), str(API_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import backup_restore as br  # noqa: E402
import run_isolated_tests as runner  # noqa: E402
from app import db as app_db  # noqa: E402
from app import portfolio_subportfolio as subp  # noqa: E402
from app import version as app_ver  # noqa: E402

BJ_TZ = subp.BJ_TZ


def _ts(y: int, mo: int, d: int, h: int, mi: int, s: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=BJ_TZ).timestamp())


# ---------------------------------------------------------------------------
# 1. Unified version source
# ---------------------------------------------------------------------------

def test_unified_version_source_across_repo():
    ver_file = (ROOT / 'VERSION').read_text(encoding='utf-8-sig').strip()
    assert ver_file == '2.0.0'
    assert app_ver.APP_VERSION == ver_file
    assert app_ver.FALLBACK_VERSION == ver_file
    pkg = json.loads((ROOT / 'apps' / 'web' / 'package.json').read_text(encoding='utf-8'))
    assert pkg['version'] == ver_file
    lock = json.loads((ROOT / 'apps' / 'web' / 'package-lock.json').read_text(encoding='utf-8'))
    assert lock['version'] == ver_file
    assert lock['packages']['']['version'] == ver_file
    vite_src = (ROOT / 'apps' / 'web' / 'vite.config.ts').read_text(encoding='utf-8')
    assert '__APP_VERSION__' in vite_src and '../../VERSION' in vite_src
    main_src = (API_DIR / 'app' / 'main.py').read_text(encoding='utf-8')
    assert 'APP_VERSION' in main_src and "'version':APP_VERSION" in main_src


# ---------------------------------------------------------------------------
# 2. Backup safety guards & full isolated backup -> tamper -> drill-restore
# ---------------------------------------------------------------------------

def test_backup_refuses_pgdata_and_nonempty_targets(tmp_path: Path):
    fake_pgdata = tmp_path / 'pgdata'
    fake_pgdata.mkdir()
    (fake_pgdata / 'PG_VERSION').write_text('17\n', encoding='ascii')

    with pytest.raises(RuntimeError, match='PG_VERSION|PGDATA'):
        br.run_backup(
            db_url='postgresql+psycopg://u:p@127.0.0.1:59999/portfolio_test',
            out_dir=tmp_path / 'out',
            uploads_dir=fake_pgdata,
            allow_custom_dir=True,
        )

    # Refuses writing outside var/private without --allow-custom-dir
    with pytest.raises(RuntimeError, match='var/private'):
        br.run_backup(
            db_url='postgresql+psycopg://u:p@127.0.0.1:59999/portfolio_test',
            out_dir=tmp_path / 'outside_private',
            allow_custom_dir=False,
        )

    # Refuses non-empty backup output dir
    nonempty = tmp_path / 'nonempty'
    nonempty.mkdir()
    (nonempty / 'keep.txt').write_text('x', encoding='utf-8')
    with pytest.raises(RuntimeError, match='非空'):
        br.run_backup(
            db_url='postgresql+psycopg://u:p@127.0.0.1:59999/portfolio_test',
            out_dir=nonempty,
            allow_custom_dir=True,
        )


def test_backup_refuses_recursion_and_reparse_escape(tmp_path: Path):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    nested_out = uploads / 'nested_backup'
    with pytest.raises(RuntimeError, match='递归|包含|重叠'):
        br.run_backup(
            db_url='postgresql+psycopg://u:p@127.0.0.1:59999/portfolio_test',
            out_dir=nested_out,
            uploads_dir=uploads,
            data_sources_dir=tmp_path / 'missing_sources',
            allow_custom_dir=True,
        )

    outside_file = tmp_path / 'secret_outside.txt'
    outside_file.write_text('outside', encoding='utf-8')
    link_path = uploads / 'escaped_link.txt'
    created_link = False
    try:
        os.symlink(outside_file, link_path)
        created_link = True
    except (OSError, NotImplementedError):
        # Fallback on Windows without symlink privilege: create a directory junction via mklink /J
        outside_dir = tmp_path / 'outside_dir'
        outside_dir.mkdir()
        (outside_dir / 'x.txt').write_text('x', encoding='utf-8')
        j_path = uploads / 'escaped_junction'
        res = subprocess.run(['cmd', '/c', 'mklink', '/J', str(j_path), str(outside_dir)], capture_output=True, text=True)
        if res.returncode == 0:
            created_link = True

    if created_link:
        with pytest.raises(RuntimeError, match='符号链接|联接|逃逸'):
            br.run_backup(
                db_url='postgresql+psycopg://u:p@127.0.0.1:59999/portfolio_test',
                out_dir=tmp_path / 'out_link',
                uploads_dir=uploads,
                data_sources_dir=tmp_path / 'missing_sources',
                allow_custom_dir=True,
            )


def test_full_isolated_backup_tamper_detection_and_restore_drill(tmp_path: Path):
    """Run complete backup -> same-snapshot consistency -> settings digest sensitivity ->
    missing voucher refusal -> verify -> tamper fail -> isolated restore drill with real
    Base.metadata schema and 2 mock owners, strictly inside brand-new ephemeral PG clusters.
    """
    pg_bin = runner.find_pg_bin()
    ascii_root, _ = runner.resolve_ascii_safe_temp_root(None)
    port = runner.pick_free_loopback_port()
    src_cluster = runner.IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=ascii_root, port=port)

    # Prepare mock uploads, data/sources, and supplement file (zero real user data)
    uploads_dir = tmp_path / 'mock_uploads'
    uploads_dir.mkdir()
    (uploads_dir / 'voucher_owner_a.csv').write_text('ts,kind,symbol,qty\n2026-12-20,BUY,SOL,10\n', encoding='utf-8')
    (uploads_dir / 'nested').mkdir()
    (uploads_dir / 'nested' / 'receipt_owner_b.txt').write_text('mock-receipt-b', encoding='utf-8')
    data_sources_dir = tmp_path / 'mock_data_sources'
    data_sources_dir.mkdir()
    (data_sources_dir / 'sample_statement.json').write_text('{"synthetic": true}', encoding='utf-8')
    supp_file = tmp_path / 'calendar_supplements.json'
    supp_file.write_text(json.dumps({'_schema': {'note': 'mock'}}), encoding='utf-8')

    backup_out = tmp_path / 'backup_bundle'
    restore_files_dir = tmp_path / 'restored_files'

    try:
        src_url = src_cluster.start()
        # Use REAL production SQLAlchemy Base.metadata schema!
        engine = create_engine(src_url)
        try:
            app_db.Base.metadata.create_all(engine)
        finally:
            engine.dispose()

        import psycopg
        conn_url = src_url.replace('postgresql+psycopg://', 'postgresql://')
        with psycopg.connect(conn_url, autocommit=True) as conn:
            conn.execute("""
                CREATE TABLE alembic_version (version_num TEXT NOT NULL);
                INSERT INTO alembic_version VALUES ('mock_rev_real_meta');
                INSERT INTO accounts (id, owner_id, name, platform, currency) VALUES
                    ('acc_a', 'owner_a', 'OKX A', 'okx', 'USDT'),
                    ('acc_a_usd', 'owner_a', 'Broker A', 'manual', 'USD'),
                    ('acc_b', 'owner_b', 'Alipay B', 'manual', 'CNY');
                INSERT INTO import_batches (id, owner_id, account_id, filename, sha256, storage_key, status, version, payload, created_at) VALUES
                    ('b1', 'owner_a', 'acc_a', 'voucher_owner_a.csv', 'abc', 'voucher_owner_a.csv', 'done', 1, '{}'::json, NOW()),
                    ('b2', 'owner_b', 'acc_b', 'receipt_owner_b.txt', 'def', 'nested/receipt_owner_b.txt', 'done', 1, '{}'::json, NOW());
                INSERT INTO events (id, owner_id, account_id, batch_id, source_id, occurred_at, kind, symbol, currency, quantity, price, fee, fee_currency, active, evidence) VALUES
                    ('e1', 'owner_a', 'acc_a', 'b1', 's1', NOW(), 'BUY', 'SOL', 'USDT', 10.5, 100, 0.05, 'USDT', 1, '{}'::json),
                    ('e2', 'owner_a', 'acc_a', 'b1', 's2', NOW(), 'BUY', 'SOL', 'USDT', 2.0, 105, 0.01, 'USDT', 1, '{}'::json),
                    ('e3', 'owner_b', 'acc_b', 'b2', 's3', NOW(), 'BUY', 'FUND', 'CNY', 100.0, 1.5, 0.15, 'CNY', 1, '{}'::json);
                INSERT INTO manual_snapshots (owner_id, account_id, id, symbol, value, profit_kind, asset_type, market, market_symbol, note, archived, as_of, created_at) VALUES
                    ('owner_a', 'acc_a_usd', 'm1', 'AAPL', 5000.25, 'total', 'stock', 'US', 'AAPL', '', false, NOW(), NOW()),
                    ('owner_a', 'missing_acc', 'm_orphan', 'ORPH', 777.50, 'total', 'stock', 'US', 'ORPH', '', false, NOW(), NOW()),
                    ('owner_b', 'acc_b', 'm2', 'BOND', 12000.50, 'total', 'fund', 'FUND_CN', '000001', '', false, NOW(), NOW());
                INSERT INTO settings (key, value) VALUES
                    ('portfolio_cash:owner_a', '{"USD": "1000.50", "CNY": "500"}'::json),
                    ('portfolio_cash:owner_b', '{"CNY": "2000"}'::json),
                    ('pos_actions:owner_a', '{"items": [{"currency": "USD", "amount": "120"}]}'::json),
                    ('dca_execs:owner_a', '{"items": [{"currency": "CNY", "amount": "300"}]}'::json),
                    ('dca_plans:owner_b', '{"items": [{"currency": "MYR", "amount": "450"}]}'::json),
                    ('pnlcal:owner_a:USD:2026-12-20', '{"net": "10"}'::json),
                    ('pnlcal:owner_b:CNY:2026-12-20', '{"net": "20"}'::json),
                    ('livepnl_assets:owner_a:2026-12-20', '{"assets": {"stock:AAPL": {"currency": "USD", "points": [{"ts": 1}]}}}'::json),
                    ('portfolio_live:owner_a:2026-12-20', '{"curve_version": 2, "per_currency": {"USD": {}}, "points": [{"ts": 1}, {"ts": 2}]}'::json);
            """)

        # 0. Missing DB-referenced voucher MUST abort backup!
        empty_uploads = tmp_path / 'empty_uploads'
        empty_uploads.mkdir()
        with pytest.raises(RuntimeError, match='凭证文件缺失'):
            br.run_backup(
                db_url=src_url,
                out_dir=tmp_path / 'backup_missing_voucher',
                uploads_dir=empty_uploads,
                data_sources_dir=data_sources_dir,
                supplements_file=supp_file,
                pg_bin=pg_bin,
                allow_custom_dir=True,
            )

        # 1. Backup with concurrent write injected right before pg_dump runs (proves shared MVCC snapshot!)
        real_subproc_run = subprocess.run
        injected = {'done': False}

        def _injecting_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and '--snapshot' in cmd and not injected['done']:
                injected['done'] = True
                with psycopg.connect(conn_url, autocommit=True) as wconn:
                    wconn.execute(
                        "INSERT INTO accounts (id, owner_id, name, platform, currency) "
                        "VALUES ('acc_after_snap', 'owner_a', 'Late Write', 'manual', 'EUR')"
                    )
            return real_subproc_run(cmd, *args, **kwargs)

        with patch.object(br.subprocess, 'run', side_effect=_injecting_run):
            b_res = br.run_backup(
                db_url=src_url,
                out_dir=backup_out,
                uploads_dir=uploads_dir,
                data_sources_dir=data_sources_dir,
                supplements_file=supp_file,
                pg_bin=pg_bin,
                allow_custom_dir=True,
            )
        assert injected['done'] is True
        manifest = b_res['manifest']
        assert manifest['app_version'] == app_ver.APP_VERSION
        assert manifest['database']['snapshot_isolation'] == 'REPEATABLE READ READ ONLY'
        assert manifest['database']['snapshot_id']
        assert manifest['database']['referenced_vouchers_checked'] == 2
        assert manifest['database']['alembic_revision'] == 'mock_rev_real_meta'
        # The concurrent write MUST NOT appear in the snapshot-pinned backup!
        assert manifest['database']['table_counts']['accounts'] == 3
        assert sorted(manifest['database']['owner_baseline'].keys()) == ['owner_a', 'owner_b']
        assert manifest['database']['owner_baseline']['owner_a']['events_count'] == 2
        # manual_snapshots joined via owner_id+account_id, preserving unmatched row!
        oa_ms = manifest['database']['owner_baseline']['owner_a']['manual_snapshots_by_currency']
        assert oa_ms['USD']['value_sum'] == '5000.25'
        assert oa_ms['UNMATCHED']['value_sum'] == '777.5'
        assert manifest['database']['owner_baseline']['owner_a']['manual_snapshots_unmatched_count'] == 1
        assert manifest['database']['owner_baseline']['owner_b']['manual_snapshots_by_currency']['CNY']['value_sum'] == '12000.5'
        # All 7 required settings prefixes present with per-owner digests & currency rollups
        ss = manifest['database']['settings_summary']
        for pref in ('portfolio_cash:', 'pos_actions:', 'dca_execs:', 'dca_plans:', 'pnlcal:', 'livepnl_assets:', 'portfolio_live:'):
            assert pref in ss
            assert ss[pref]['key_count'] >= 1
        assert ss['portfolio_cash:']['owners']['owner_a']['by_currency']['USD']['amount_sum'] == '1000.5'
        assert ss['livepnl_assets:']['owners']['owner_a']['by_currency']['USD']['points_count'] == 1
        assert ss['portfolio_live:']['owners']['owner_a']['by_currency']['USD']['points_count'] == 2
        # Ensure data/sources file is included and NO secret values leaked into manifest
        assert any(f['rel_path'] == 'data_sources/sample_statement.json' for f in manifest['files'])
        m_text = json.dumps(manifest)
        assert src_cluster.password not in m_text
        assert '1000.50' not in json.dumps(ss['portfolio_cash:']['owners']['owner_a']['content_sha256'])

        # 2. Same-key different-value detection on settings digest!
        before_cash_sha = ss['portfolio_cash:']['owners']['owner_a']['content_sha256']
        with psycopg.connect(conn_url, autocommit=True) as conn:
            conn.execute(
                "UPDATE settings SET value = '{\"USD\": \"9999.99\", \"CNY\": \"500\"}'::json "
                "WHERE key = 'portfolio_cash:owner_a'"
            )
        after_baseline = br._collect_db_baseline(src_url)
        after_cash_sha = after_baseline['settings_summary']['portfolio_cash:']['owners']['owner_a']['content_sha256']
        assert after_baseline['settings_summary']['portfolio_cash:']['key_count'] == ss['portfolio_cash:']['key_count']
        assert after_cash_sha != before_cash_sha

        # 3. Verify valid backup
        v_res = br.verify_backup(backup_out, pg_bin=pg_bin)
        assert v_res['ok'] is True

        # 4. Tamper test on a copy -> MUST fail verification!
        tampered = tmp_path / 'backup_tampered'
        shutil.copytree(backup_out, tampered)
        (tampered / 'files' / 'uploads' / 'voucher_owner_a.csv').write_text('TAMPERED!', encoding='utf-8')
        with pytest.raises(RuntimeError, match='SHA-256'):
            br.verify_backup(tampered, pg_bin=pg_bin)

        # 5. Restore drill into brand-new isolated cluster & new empty dir (must match pre-concurrent-write snapshot!)
        d_res = br.drill_restore(
            backup_dir=backup_out,
            restore_files_dir=restore_files_dir,
            pg_bin=pg_bin,
            keep_restored_files=True,
        )
        assert d_res['ok'] is True
        assert d_res['table_counts']['accounts'] == 3
        assert d_res['reconciled_owners'] == ['owner_a', 'owner_b']
        assert (restore_files_dir / 'uploads' / 'voucher_owner_a.csv').exists()
        assert (restore_files_dir / 'uploads' / 'nested' / 'receipt_owner_b.txt').read_text(encoding='utf-8') == 'mock-receipt-b'
        assert (restore_files_dir / 'data_sources' / 'sample_statement.json').exists()

        # 6. Refuses restoring into non-empty directory
        with pytest.raises(RuntimeError, match='必须为空'):
            br.drill_restore(backup_dir=backup_out, restore_files_dir=restore_files_dir, pg_bin=pg_bin)
    finally:
        src_cluster.cleanup(keep_dir=False)


# ---------------------------------------------------------------------------
# 3. P3 independent sub-asset internal-gap self-heal acceptance
# ---------------------------------------------------------------------------

def test_p3_independent_sub_asset_internal_gap_self_heals_and_is_idempotent():
    d = date(2026, 12, 20)
    t0 = _ts(2026, 12, 20, 0, 0)
    t_0127 = _ts(2026, 12, 20, 1, 27)
    t_0600_trade = _ts(2026, 12, 20, 6, 0)
    t_1341 = _ts(2026, 12, 20, 13, 41)
    t_now = _ts(2026, 12, 20, 14, 0)

    # Pre-existing independent sub-asset doc with a 12-hour internal gap & a real trade point inside!
    existing_sub = {
        'schema': subp.SUB_ASSETS_SCHEMA_VERSION,
        'date': d.isoformat(),
        'latest_seq': 10,
        'curve_version': 1,
        'assets': {
            'crypto:SOL': {
                'asset_key': 'crypto:SOL',
                'symbol': 'SOL',
                'currency': 'USDT',
                'category': 'crypto',
                'active_market': 'CRYPTO',
                'valuation_tier': 'market_quote',
                'valuation_label': '市场实时报价',
                'is_feeder_est': False,
                'points': [
                    {'ts': t0, 't': '00:00', 'val': '1000', 'pnl': '0', 'backfilled': False, 'is_trade': False, 'intraday_quote': True},
                    {'ts': t_0127, 't': '01:27', 'val': '1003', 'pnl': '3', 'backfilled': False, 'is_trade': False, 'intraday_quote': True},
                    {'ts': t_0600_trade, 't': '06:00', 'val': '1505', 'pnl': '5', 'backfilled': False, 'is_trade': True, 'intraday_quote': False},
                    {'ts': t_1341, 't': '13:41', 'val': '1512', 'pnl': '12', 'backfilled': False, 'is_trade': False, 'intraday_quote': True},
                ],
                'capital_flows': [],
            }
        },
    }

    # Upstream real 5m bars covering the missing 01:27 -> 06:00 and 06:00 -> 13:41 internal gaps,
    # including a genuine trade point at 04:00 that must NOT be falsely tagged backfilled=True.
    t_0400_trade = _ts(2026, 12, 20, 4, 0)
    raw_pts = [
        {'ts': _ts(2026, 12, 20, 3, 0), 't': '03:00', 'val': '995', 'pnl': '-5', 'is_trade': False},
        {'ts': t_0400_trade, 't': '04:00', 'val': '1200', 'pnl': '0', 'is_trade': True},
        {'ts': _ts(2026, 12, 20, 9, 0), 't': '09:00', 'val': '1509', 'pnl': '9', 'is_trade': False},
        {'ts': _ts(2026, 12, 20, 12, 0), 't': '12:00', 'val': '1511', 'pnl': '11', 'is_trade': False},
    ]
    eval_res = {
        'per_asset_records': {
            'crypto:SOL': {
                'asset_key': 'crypto:SOL',
                'symbol': 'SOL',
                'currency': 'USDT',
                'market': 'CRYPTO',
                'asset_type': 'crypto',
                'category': 'crypto',
                'active_market': 'CRYPTO',
                'valuation_tier': 'market_quote',
                'valuation_label': '市场实时报价',
                'is_feeder_est': False,
                'is_unvalued': False,
                'open_val': '1000',
                'close_val': '1512',
                'pnl': '12',
                'points': raw_pts,
                'capital_flows': [],
            }
        }
    }
    stored_doc = {
        'latest_seq': 11,
        'curve_version': 1,
        'points': [{'ts': t0, 't': '00:00'}, {'ts': t_now, 't': '14:00'}],
        'fx_open': {'rates': {'USDT': '7.2'}},
        'fx_close': {'rates': {'USDT': '7.2'}},
        'updated_at': datetime.fromtimestamp(t_now, timezone.utc).isoformat(),
    }

    saved: dict[str, dict] = {}

    class _FakeRow:
        def __init__(self, v):
            self.value = v

    class _FakeSession:
        def get(self, model, key):
            return _FakeRow(existing_sub)

    with patch.object(subp, '_upsert_setting', lambda s, k, v: saved.__setitem__(k, v)):
        changed_1: dict = {}
        sub1 = subp.persist_per_asset_live_day(
            _FakeSession(), 'u1', d, eval_res, stored_doc,
            need_full_rebuild=False, mark_backfilled=True, sub_changed_out=changed_1,
        )
        assert changed_1['internal_changed'] is True
        assert changed_1['healed_internal_assets'] == ['crypto:SOL']

        pts1 = sub1['assets']['crypto:SOL']['points']
        tss1 = [p['ts'] for p in pts1]
        assert tss1 == sorted(set(tss1))
        # All 3 genuine internal gap bars inserted and marked backfilled=True; trade point stays backfilled=False!
        by_ts = {p['ts']: p for p in pts1}
        for rp in raw_pts:
            assert rp['ts'] in by_ts
            if rp.get('is_trade'):
                assert by_ts[rp['ts']]['is_trade'] is True
                assert by_ts[rp['ts']]['backfilled'] is False
            else:
                assert by_ts[rp['ts']]['backfilled'] is True
        # Real trade point permanently preserved untouched!
        assert by_ts[t_0600_trade]['is_trade'] is True
        assert by_ts[t_0600_trade]['backfilled'] is False
        assert by_ts[t_0600_trade]['pnl'] == '5'

        # Repeat identical call -> 100% idempotent (internal_changed=False)
        existing_sub_2 = sub1
        class _FakeSession2:
            def get(self, model, key):
                return _FakeRow(existing_sub_2)

        changed_2: dict = {}
        sub2 = subp.persist_per_asset_live_day(
            _FakeSession2(), 'u1', d, eval_res, stored_doc,
            need_full_rebuild=False, mark_backfilled=True, sub_changed_out=changed_2,
        )
        assert changed_2['internal_changed'] is False
        assert len(sub2['assets']['crypto:SOL']['points']) == len(pts1)
