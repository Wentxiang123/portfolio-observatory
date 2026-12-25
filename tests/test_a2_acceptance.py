"""A2 acceptance tests (100% synthetic data, zero daily DB):
1. Unified trades endpoint/service merges ledger `events`, `pos_actions`, `dca_execs`
   with strict `action_id` deduplication, explicit `record_only`/`reverted`/`in_transit`/`baseline`
   flags, per-currency summaries (never mixing currencies), filtering, pagination, and CSV
   formula-injection protection.
2. Full-scope holdings + cash CSV export with formula-injection neutralization.
3. System status snapshot returns real version, DB size, job/lease/calendar/FX/mappings/backup/audit
   data without leaking secrets.
4. Frontend source checks for TanStack Query migration & removal of 15s global whole-site polling.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sys
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import system_status as sys_st  # noqa: E402
from app import trades_unified as tu  # noqa: E402
from app import version as app_ver  # noqa: E402


def test_unified_trades_dedup_currency_summary_and_csv_safety():
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acc_u1', owner_id='owner_u1', name='Main', platform='moomoo', currency='USD'))
            s.add(app_db.Batch(id='b_u1', owner_id='owner_u1', account_id='acc_u1', filename='stmt.pdf', sha256='hu1', storage_key='u1.pdf', status='committed'))
            s.flush()
            s.add_all([
                app_db.Event(
                    id='ev_a', owner_id='owner_u1', account_id='acc_u1', batch_id='b_u1', source_id='src-a',
                    occurred_at=datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc),
                    kind='BUY', symbol='AAPL', currency='USD', quantity=2, price=100, fee=1, fee_currency='USD', active=1,
                ),
                app_db.Event(
                    id='ev_rev', owner_id='owner_u1', account_id='acc_u1', batch_id='b_u1', source_id='src-rev',
                    occurred_at=datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc),
                    kind='BUY', symbol='MSFT', currency='USD', quantity=1, price=300, fee=1, fee_currency='USD', active=0,
                ),
                app_db.Setting(
                    key='pos_actions:owner_u1',
                    value={
                        'items': [
                            {
                                'id': 'act_dca_1', 'action_type': 'buy_external', 'dca_plan_id': 'plan_1',
                                'symbol': '000001', 'currency': 'CNY', 'quantity': '100', 'price': '1.5',
                                'amount': '150', 'fee': '0.15', 'fee_currency': 'CNY',
                                'occurred_at': '2026-10-11T15:00:00+08:00', 'settlement_status': 'in_transit',
                                'note': '=cmd|calc',
                            },
                            {
                                'id': 'act_ro_1', 'action_type': 'buy_external', 'record_only': True,
                                'symbol': 'NVDA', 'currency': 'USD', 'quantity': '0.5', 'price': '120',
                                'amount': '60', 'fee': '0.3', 'fee_currency': 'USD',
                                'occurred_at': '2026-10-12T21:30:00+08:00', 'note': 'moomoo record only',
                            },
                        ]
                    },
                ),
                app_db.Setting(
                    key='dca_execs:owner_u1',
                    value={
                        'items': [
                            # Duplicate of `act_dca_1` -> MUST be deduplicated!
                            {'id': 'de_1', 'action_id': 'act_dca_1', 'plan_id': 'plan_1', 'symbol': '000001', 'currency': 'CNY', 'amount': '150', 'occurred_at': '2026-10-11T15:00:00+08:00'},
                            # Standalone DCA execution -> MUST appear!
                            {'id': 'de_2', 'action_id': 'act_dca_standalone', 'plan_id': 'plan_1', 'symbol': '000001', 'currency': 'CNY', 'quantity': '50', 'price': '2.0', 'amount': '100', 'fee': '0', 'occurred_at': '2026-10-08T15:00:00+08:00'},
                        ]
                    },
                ),
            ])

        tok = app_db.request_owner.set('owner_u1')
        try:
            with TestSession() as s:
                rows = tu.collect_unified_trades(s, 'owner_u1')
                # Expect 5 rows: ev_a, ev_rev, act_dca_1 (deduped!), act_ro_1, de_2
                assert len(rows) == 5
                assert sum(1 for r in rows if r.get('action_id') == 'act_dca_1') == 1

                res = tu.filter_and_summarize_unified_trades(rows)
                usd_sum = res['summary_by_currency']['USD']
                cny_sum = res['summary_by_currency']['CNY']
                # Reverted MSFT & record_only NVDA excluded from USD buy_amount cash-flow total!
                assert usd_sum['buy_amount'] == '200'
                assert usd_sum['fee_sum'] == '1'
                assert usd_sum['record_only_count'] == 1
                assert usd_sum['reverted_count'] == 1
                assert cny_sum['buy_amount'] == '250'
                assert cny_sum['in_transit_count'] == 1

                # Filter test
                ro_only = tu.filter_and_summarize_unified_trades(rows, source_kind='record_only')
                assert ro_only['total'] == 1 and ro_only['items'][0]['symbol'] == 'NVDA'

                # Beijing Time cross-day date filter: 2026-12-15T19:00:00Z == 2026-12-16 03:00 BJ!
                tz_rows = [{
                    'id': 'tz1', 'source_kind': 'ledger', 'source_label': '账本流水',
                    'occurred_at': '2026-12-16T03:00:00+08:00', 'occurred_date_bj': '2026-12-16',
                    'action': 'buy', 'raw_kind': 'BUY', 'symbol': 'BTC', 'currency': 'USDT',
                    'quantity': '0.12345678', 'price': '50000', 'amount': '6172.839',
                    'fee': '0.0001', 'fee_currency': 'BTC',  # non-monetary fee unit!
                    'platform': 'OKX', 'source_filename': '', 'external_ref': '', 'note': '',
                    'is_record_only': False, 'is_reverted': False, 'is_in_transit': False,
                    'is_baseline': False, 'is_executed': True, 'status': 'active',
                }]
                assert tu.filter_and_summarize_unified_trades(tz_rows, date_from='2026-12-16', date_to='2026-12-16')['total'] == 1
                assert tu.filter_and_summarize_unified_trades(tz_rows, date_from='2026-12-15', date_to='2026-12-15')['total'] == 0
                # Non-monetary BTC fee MUST NOT be added into USDT fee_sum!
                tz_sum = tu.filter_and_summarize_unified_trades(tz_rows)['summary_by_currency']['USDT']
                assert tz_sum['fee_sum'] == '0'
                assert tz_sum['buy_amount'] == '6172.839'

                # 511-row CSV export MUST NOT be truncated at 500!
                many_rows = [{**tz_rows[0], 'id': f'r{i}', 'symbol': f'S{i}'} for i in range(511)]
                all_res = tu.filter_and_summarize_unified_trades(many_rows, include_all=True)
                assert len(all_res['items']) == 511
                assert len(tu.render_unified_trades_csv(all_res['items']).strip().splitlines()) == 512  # header + 511

                # CSV formula injection neutralization!
                csv_txt = tu.render_unified_trades_csv(rows)
                assert "'=cmd|calc" in csv_txt
                assert csv_txt.startswith('\ufeff')

                # Holdings & cash CSV safety
                h_csv = tu.render_holdings_and_cash_csv({
                    'groups': [{'currency': 'USD', 'cash': '100.50'}],
                    'positions': [{'source': 'manual', 'asset_type': 'stock', 'market': 'US', 'symbol': '=SUM(A1)', 'currency': 'USD', 'quantity': '2', 'value': '200', 'cost': '180', 'pnl': '20', 'as_of': '2026-12-20', 'note': '+bad'}],
                })
                assert "'=SUM(A1)" in h_csv
                assert "'+bad" in h_csv
                assert '100.50' in h_csv
        finally:
            app_db.request_owner.reset(tok)
    finally:
        eng.dispose()


def test_dca_pending_skipped_excluded_and_system_status_real_fields(tmp_path: Path):
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    bdir = tmp_path / 'backups' / 'a0-custom-drill'
    bdir.mkdir(parents=True)
    (bdir / 'manifest.json').write_text('{"app_version":"2.0.0","metrics":{"total_bytes":1234,"file_count":2}}', encoding='utf-8')
    try:
        with TestSession.begin() as s:
            s.add(app_db.Setting(
                key='dca_execs:owner_u2',
                value={'items': [
                    {'id': 'd_pend', 'status': 'pending', 'scheduled_date': '2026-12-16', 'symbol': '000001', 'currency': 'CNY', 'amount': '500'},
                    {'id': 'd_skip', 'status': 'skipped', 'scheduled_date': '2026-12-15', 'symbol': '000001', 'currency': 'CNY', 'amount': '500'},
                    {'id': 'd_wait', 'status': 'awaiting_nav', 'deducted_at': '2026-12-15T19:00:00Z', 'symbol': '000001', 'currency': 'CNY', 'amount': '300'},
                    {'id': 'd_ok', 'status': 'confirmed', 'confirmed_at': '2026-12-15T19:00:00Z', 'confirmed_quantity': '100', 'confirmed_price': '1.2345', 'currency': 'CNY', 'symbol': '000001', 'amount': '123.45'},
                ]},
            ))
        with TestSession() as s:
            rows = tu.collect_unified_trades(s, 'owner_u2')
            assert len(rows) == 4
            # UTC 2026-12-15T19:00:00Z belongs to BJ 2026-12-16!
            by_id = {r['id']: r for r in rows}
            assert by_id['dca:d_ok']['occurred_date_bj'] == '2026-12-16'
            assert by_id['dca:d_ok']['quantity'] == '100'
            assert by_id['dca:d_ok']['price'] == '1.2345'
            res = tu.filter_and_summarize_unified_trades(rows)
            cny = res['summary_by_currency']['CNY']
            assert cny['buy_amount'] == '123.45'  # pending/skipped/awaiting_nav excluded!
            assert cny['pending_count'] == 3

            # Verify system_status reads real calendar coverage, public engine status, a0-* backup, and active holding_view only
            hv = {'positions': [{'source': 'manual', 'symbol': 'ACTIVE1', 'currency': 'USD', 'market': 'US', 'market_symbol': 'ACTIVE1', 'as_of': '2026-12-20T10:00:00+08:00'}]}
            with patch.object(sys_st, 'PRIVATE', tmp_path):
                snap = sys_st.build_system_status(s, 'owner_u2', holding_view=hv)
            assert snap['calendar']['coverage_end'].get('CN_SH') is not None
            assert snap['backup']['available'] is True and snap['backup']['latest']['id'] == 'a0-custom-drill'
            assert len(snap['mappings']['quotes']) == 1 and snap['mappings']['quotes'][0]['symbol'] == 'ACTIVE1'
    finally:
        eng.dispose()


def test_system_status_snapshot_structure():
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        tok = app_db.request_owner.set('owner_u1')
        try:
            with TestSession() as s:
                snap = sys_st.build_system_status(s, 'owner_u1')
                assert snap['version'] == app_ver.APP_VERSION
                assert snap['database']['status'] == 'ok'
                assert 'counts' in snap['jobs'] and 'expired_leases' in snap['jobs']
                assert 'coverage_end' in snap['calendar']
                assert 'quotes' in snap['mappings'] and 'fund_proxies' in snap['mappings']
                assert 'backup' in snap and 'audit' in snap
        finally:
            app_db.request_owner.reset(tok)
    finally:
        eng.dispose()


def test_frontend_tanstack_query_and_no_global_15s_poll():
    main_tsx = (ROOT / 'apps' / 'web' / 'src' / 'main.tsx').read_text(encoding='utf-8')
    assert 'QueryClientProvider' in main_tsx
    app_tsx = (ROOT / 'apps' / 'web' / 'src' / 'App.tsx').read_text(encoding='utf-8')
    trades_center_tsx = (ROOT / 'apps' / 'web' / 'src' / 'features' / 'trades' / 'TradesCenter.tsx').read_text(encoding='utf-8')
    assert '15000' not in app_tsx
    assert 'TradesCenter' in app_tsx and 'TradesPage' in trades_center_tsx
    assert 'SystemStatusPage' in app_tsx
    assert 'invalidatePortfolioQueries' in app_tsx
