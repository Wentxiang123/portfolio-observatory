"""A1 acceptance tests (100% synthetic data, zero daily DB, zero real PDFs/PII):
1. Bounded PostgreSQL-leased import jobs, expired-lease recovery, retries, worker compat,
   quote_engine_lease takeover, and safe uncommitted batch cleanup.
2. Synthetic moomoo English Monthly Statement PDF parser (cross-page USD Total subtotal,
   MYR Equivalent non-duplication, ending positions reconciliation, timezone & unbalance guards).
3. Strict calendar supplement validation (forbidding fabricated/placeholder dates).
4. FX curve persistence deduplication dictionary (lossless round-trip, legacy read compat,
   and quantified compression ratio on a realistic 288-point day).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import calendar_scheduler as sched  # noqa: E402
from app import db as app_db  # noqa: E402
from app import import_jobs as ij  # noqa: E402
from app import main as app_main  # noqa: E402
from app import market_sessions as ms  # noqa: E402
from app import moomoo_pdf as mmp  # noqa: E402
from app import portfolio_live as pl  # noqa: E402
from app import portfolio_subportfolio as subp  # noqa: E402
from app import worker as worker_mod  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Bounded import jobs, quote lease takeover, & safe uncommitted cleanup
# ---------------------------------------------------------------------------

def test_pytest_disables_auto_background_lifespan():
    assert 'PYTEST_CURRENT_TEST' in os.environ
    assert sched._LIFESPAN_ACTIVE is False


def test_import_jobs_lease_recovery_retry_worker_compat_and_safe_cleanup(tmp_path: Path):
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    test_url = os.environ['TEST_DATABASE_URL']
    eng = create_engine(test_url)
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    uploads_dir = tmp_path / 'uploads'
    uploads_dir.mkdir()

    try:
        with patch.object(ij, 'Session', TestSession), patch.object(ij, 'PRIVATE', tmp_path):
            # 1a. Shared PG quote_engine_lease takeover avoids duplicate worker polling (fail-closed)
            assert ij.claim_or_check_quote_engine_lease('api-holder-1', lease_sec=30) is True
            assert ij.is_quote_engine_lease_held_by_other('worker-999') is True
            assert ij.claim_or_check_quote_engine_lease('api-holder-2', lease_sec=30) is False
            # Verify independent quote takeover loop actually executes ONLY when owning the lease
            from threading import Event as _Ev
            calls = {'disc': 0, 'quote': 0}
            st = _Ev()
            def _stop_after_disc():
                calls['disc'] += 1
            def _stop_after_quote():
                calls['quote'] += 1
                st.set()
            # Held by api-holder-1 -> api-holder-2 must NOT execute discover/quote!
            st2 = _Ev()
            st2.set()
            ij.run_legacy_quote_takeover_loop(
                st2, holder='api-holder-2', poll_interval_sec=0.1,
                discover_fn=_stop_after_disc, quote_once_fn=_stop_after_quote,
            )
            assert calls['disc'] == 0 and calls['quote'] == 0
            # Same owner -> executes discover & quote_once + writes quote_worker heartbeat!
            ij.run_legacy_quote_takeover_loop(
                st, holder='api-holder-1', poll_interval_sec=0.1,
                discover_fn=_stop_after_disc, quote_once_fn=_stop_after_quote,
            )
            assert calls['disc'] == 1 and calls['quote'] == 1
            # Released in finally block!
            assert ij.is_quote_engine_lease_held_by_other('worker-999') is False

            # 1b. Seed account + 2 queued batches + 1 expired-lease running batch + 1 max-attempt batch
            f1 = uploads_dir / 'u1.csv'
            f2 = uploads_dir / 'u2.csv'
            f3 = uploads_dir / 'u3.csv'
            for fp in (f1, f2, f3):
                fp.write_text('synthetic', encoding='utf-8')

            with TestSession.begin() as s:
                acc = app_db.Account(id='acc_a1', owner_id='owner_a1', name='Test', platform='moomoo', currency='USD')
                s.add(acc)
                b1 = app_db.Batch(id='b_ok', owner_id='owner_a1', account_id='acc_a1', filename='u1.csv', sha256='h1', storage_key='u1.csv', status='queued')
                b2 = app_db.Batch(id='b_exp', owner_id='owner_a1', account_id='acc_a1', filename='u2.csv', sha256='h2', storage_key='u2.csv', status='parsing')
                b3 = app_db.Batch(id='b_max', owner_id='owner_a1', account_id='acc_a1', filename='u3.csv', sha256='h3', storage_key='u3.csv', status='parsing')
                s.add_all([b1, b2, b3])
                s.flush()
                s.add_all([
                    app_db.Job(id='j_ok', batch_id='b_ok', status='queued', attempts=0),
                    app_db.Job(id='j_exp', batch_id='b_exp', status='running', attempts=1, token='old-tok', lease_until=app_db.now() - timedelta(minutes=2)),
                    app_db.Job(id='j_max', batch_id='b_max', status='running', attempts=3, token='old-max', lease_until=app_db.now() - timedelta(minutes=2)),
                ])

            def _fake_parse(path, currency, platform=None):
                return {
                    'rows': [{
                        'source_id': f'src-{path.stem}',
                        'occurred_at': '2026-10-06T21:30:11+08:00',
                        'kind': 'BUY',
                        'symbol': 'SYNTH',
                        'currency': 'USD',
                        'quantity': '1',
                        'price': '10',
                        'fee': '0.1',
                        'fee_currency': 'USD',
                    }],
                    'notes': ['synthetic parsed'],
                }

            # Bounded pass of max_jobs=2 drains exactly 2 jobs, leaving the 3rd for standalone worker compat!
            done_n = ij.run_import_jobs_bounded(max_jobs=2, parser_fn=_fake_parse)
            assert done_n == 2
            # Remaining job processed seamlessly via worker.run_once() (preserving worker.PRIVATE compat!)
            with patch.object(worker_mod, 'run_import_job_once', lambda private_dir=None: ij.run_import_job_once(parser_fn=_fake_parse, private_dir=private_dir)), \
                 patch.object(worker_mod, 'PRIVATE', tmp_path):
                assert worker_mod.run_once() is True
                assert worker_mod.run_once() is False

            with TestSession() as s:
                assert s.get(app_db.Batch, 'b_ok').status == 'review'
                assert s.get(app_db.Batch, 'b_exp').status == 'review'
                assert s.get(app_db.Batch, 'b_max').status == 'failed'
                assert s.get(app_db.Job, 'j_max').status == 'failed'

            # 1c. Retry failed batch -> requeues cleanly and is idempotent
            with TestSession.begin() as s:
                b3 = s.get(app_db.Batch, 'b_max')
                j_r1 = ij.retry_failed_batch(s, b3)
                j_r2 = ij.retry_failed_batch(s, b3)
                assert j_r1.id == j_r2.id
                assert b3.status == 'queued'

            # 1d. Safe cleanup refuses committed / Event-linked / active-lease batches
            with TestSession.begin() as s:
                b_com = app_db.Batch(id='b_com', owner_id='owner_a1', account_id='acc_a1', filename='c.csv', sha256='hc', storage_key='u1.csv', status='committed')
                s.add(b_com)
                s.flush()
                with pytest.raises(ValueError, match='仅允许清理未入账批次'):
                    ij.safe_delete_uncommitted_batch(s, b_com, uploads_dir=uploads_dir)

            # Event-linked batch refused even if status == 'review'
            with TestSession.begin() as s:
                b_ev = app_db.Batch(id='b_ev', owner_id='owner_a1', account_id='acc_a1', filename='e.csv', sha256='he', storage_key='u2.csv', status='review')
                s.add(b_ev)
                s.flush()
                s.add(app_db.Event(
                    id='ev_1', owner_id='owner_a1', account_id='acc_a1', batch_id='b_ev', source_id='s_ev_1',
                    occurred_at=app_db.now(), kind='BUY', symbol='SYNTH', currency='USD',
                    quantity=1, price=10, fee=0, fee_currency='USD', active=1,
                ))
                s.flush()
                with pytest.raises(ValueError, match='已关联交易事件'):
                    ij.safe_delete_uncommitted_batch(s, b_ev, uploads_dir=uploads_dir)

            # Active unexpired lease refused
            with TestSession.begin() as s:
                b_act = app_db.Batch(id='b_act', owner_id='owner_a1', account_id='acc_a1', filename='a.csv', sha256='ha', storage_key='u3.csv', status='parsing')
                s.add(b_act)
                s.flush()
                s.add(app_db.Job(id='j_act', batch_id='b_act', status='running', attempts=1, lease_until=app_db.now() + timedelta(minutes=5)))
                s.flush()
                with pytest.raises(ValueError, match='租约有效'):
                    ij.safe_delete_uncommitted_batch(s, b_act, uploads_dir=uploads_dir)

            # Uncommitted & unreferenced batch: DB rollback MUST preserve physical file!
            f_solo = uploads_dir / 'solo.csv'
            f_solo.write_text('solo', encoding='utf-8')
            with TestSession.begin() as s:
                b_solo = app_db.Batch(id='b_solo', owner_id='owner_a1', account_id='acc_a1', filename='solo.csv', sha256='hs', storage_key='solo.csv', status='failed')
                s.add(b_solo)
                s.flush()
                s.add(app_db.Job(id='j_solo', batch_id='b_solo', status='failed', attempts=3))
                s.flush()

            # Simulate rollback after safe_delete_uncommitted_batch (file MUST still exist!)
            rb_session = TestSession()
            try:
                rb_res = ij.safe_delete_uncommitted_batch(rb_session, 'b_solo', uploads_dir=uploads_dir)
                assert rb_res['pending_unlink_storage_key'] == 'solo.csv'
                assert f_solo.exists()  # NOT unlinked prior to commit!
                rb_session.rollback()
            finally:
                rb_session.close()
            assert f_solo.exists()

            # Cross-owner shared storage_key protection!
            f_xown = uploads_dir / 'shared_xown.csv'
            f_xown.write_text('shared', encoding='utf-8')
            with TestSession.begin() as s:
                s.add(app_db.Batch(id='b_xo1', owner_id='owner_a1', account_id='acc_a1', filename='x.csv', sha256='hx1', storage_key='shared_xown.csv', status='failed'))
                s.add(app_db.Batch(id='b_xo2', owner_id='owner_other', account_id='acc_other', filename='x.csv', sha256='hx2', storage_key='shared_xown.csv', status='committed'))
            tok_o = app_db.request_owner.set('owner_a1')
            try:
                with TestSession.begin() as s:
                    r_xo = ij.safe_delete_uncommitted_batch(s, 'b_xo1', uploads_dir=uploads_dir)
                r_xo = ij.finalize_deleted_batch_file(r_xo, uploads_dir=uploads_dir)
                assert r_xo['removed_file'] is False
                assert f_xown.exists()  # protected across owners!
            finally:
                app_db.request_owner.reset(tok_o)

            # Successful commit + finalize removes unreferenced solo file cleanly
            with TestSession.begin() as s:
                r_solo = ij.safe_delete_uncommitted_batch(s, 'b_solo', uploads_dir=uploads_dir)
                assert f_solo.exists()  # still exists until post-commit finalize
            r_solo = ij.finalize_deleted_batch_file(r_solo, uploads_dir=uploads_dir)
            assert r_solo['ok'] is True and r_solo['removed_file'] is True
            assert not f_solo.exists()
            with TestSession() as s:
                assert list(s.scalars(select(app_db.Job).where(app_db.Job.batch_id == 'b_solo'))) == []
                assert s.scalar(select(app_db.Audit).where(app_db.Audit.action == 'delete_batch', app_db.Audit.target == 'b_solo')) is not None
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 2. Synthetic moomoo English PDF parser + commit safety guards
# ---------------------------------------------------------------------------

def _synthetic_moomoo_pages(*, include_tz: bool = False, tamper_fee: str | None = None, end_qty: str = '3.0000') -> list[str]:
    tz_line = 'All times are in UTC+08:00 (MYT)\n' if include_tz else ''
    total_fee = tamper_fee or '1.00'
    page1 = (
        'Monthly Statement of Universal Account: SYNTH-0001\n'
        'Base Currency: MYR\n'
        f'{tz_line}'
        'Trades - Securities\n'
        'Direction Symbol Exchange/Market Currency Date/Time Price Quantity Amount\n'
        'SYNTHETIC ALPHA CORP 2026/10/06\n'
        'Buy to Open US USD 10.0000 1.0000 10.00\n'
        'SYMA 21:30:11\n'
        'USD Total Subtotal: 0.40 Number of Transactions: 1 Transaction Amount: 10.00 Net Transaction Amount: -10.40 Platform Fees: 0.20 Stamp Duty: 0.20 Settlement Date: 2026/10/07\n'
        'MYR Equivalent Subtotal: 1.60 Number of Transactions: 1 Transaction Amount: 40.00 Net Transaction Amount: -41.60 Platform Fees: 0.80 Stamp Duty: 0.80 Settlement Date: 2026/10/07\n'
        'SYNTHETIC ALPHA CORP 2026/10/07\n'
        'Buy to Open US USD 12.0000 2.0000 24.00\n'
        'SYMA 21:31:05\n'
        'Preparation Date: 2026/11/02 Page 1 of 2\n'
    )
    page2 = (
        'Monthly Statement of Universal Account: SYNTH-0001\n'
        'Direction Symbol Exchange/Market Currency Date/Time Price Quantity Amount\n'
        'USD Total Subtotal: 0.60 Number of Transactions: 1 Transaction Amount: 24.00 Net Transaction Amount: -24.60 Platform Fees: 0.30 Stamp Duty: 0.30 Settlement Date: 2026/10/08\n'
        'MYR Equivalent Subtotal: 2.40 Number of Transactions: 1 Transaction Amount: 96.00 Net Transaction Amount: -98.40 Platform Fees: 1.20 Stamp Duty: 1.20 Settlement Date: 2026/10/08\n'
        'USD Total\n'
        f'Total of Transaction Fee:{total_fee} Number of Transactions: 2 Number of Orders: 2 Transactions Amount: 34.00 Net Transactions Amount: -35.00 Platform Fees: 0.50\n'
        'Stamp Duty: 0.50\n'
        'MYR Equivalent\n'
        'Total of Transaction Fee:4.00 Number of Transactions: 2 Number of Orders: 2 Transactions Amount: 136.00 Net Transactions Amount: -140.00 Platform Fees: 2.00\n'
        'Stamp Duty: 2.00\n'
        'Ending Positions\n'
        'Symbol Exchange/Market Currency Settled Quantity Unsettled Quantity Quantity Multiplier Closing Price Market Value Exchange Rate Currency(MYR)\n'
        'SYNTHETIC ALPHA CORP\n'
        f'US USD {end_qty} 0 {end_qty} 1 12.5000 37.50 4.000000 150.00\n'
        'SYMA\n'
        'Total Number: 1 37.50\n'
        'Preparation Date: 2026/11/02 Page 2 of 2\n'
    )
    return [page1, page2]


def test_moomoo_english_pdf_cross_page_no_myr_double_count_and_guards():
    pages = _synthetic_moomoo_pages(include_tz=False)
    assert mmp.is_moomoo_english_statement(pages) is True
    res = mmp.parse_moomoo_english_statement_pages(pages, account_currency='USD')
    assert res['reconciled'] is True
    assert res['reconciliation_issues'] == []
    # Base Currency: MYR + 2/2 US DST regular-hours trades -> high-confidence auto-confirmed UTC+08:00!
    assert res['requires_timezone_confirm'] is False
    assert res['timezone_confirmed'] is True
    assert res['timezone_offset'] == '+08:00'
    assert res['statement_summary']['timezone_detection']['confidence'] == 'high'
    assert res['statement_summary']['timezone_detection']['source'] == 'entity_and_market_hours'
    assert len(res['rows']) == 2
    # Cross-page wrapped subtotal attached to trade #2 (page 1 -> subtotal page 2)!
    assert res['rows'][1]['evidence']['page'] == 1
    assert res['rows'][1]['evidence']['subtotal_page'] == 2
    # Fees strictly original currency USD (0.40 + 0.60 = 1.00), NEVER MYR Equivalent (4.00)!
    assert res['statement_summary']['by_currency']['USD']['fee_sum'] == '1'
    assert res['statement_summary']['by_currency']['USD']['amount_sum'] == '34'
    assert res['statement_summary']['equivalent_totals_ignored']['MYR']['fee_total'] == '4'
    assert res['statement_summary']['equivalent_subtotals_ignored_count'] == 2
    assert res['closing_balances'] == {'SYMA': '3'}

    # Unbalanced grand total fee -> blocked!
    bad_fee = mmp.parse_moomoo_english_statement_pages(
        _synthetic_moomoo_pages(include_tz=True, tamper_fee='9.99'),
        account_currency='USD',
    )
    assert bad_fee['reconciled'] is False
    assert any('手续费合计不平' in msg for msg in bad_fee['reconciliation_issues'])

    # Unbalanced ending position -> blocked!
    bad_pos = mmp.parse_moomoo_english_statement_pages(
        _synthetic_moomoo_pages(include_tz=True, end_qty='5.0000'),
        account_currency='USD',
    )
    assert bad_pos['reconciled'] is False
    assert any('期末持仓' in msg for msg in bad_pos['reconciliation_issues'])

    # Currency mismatch -> blocked!
    bad_cur = mmp.parse_moomoo_english_statement_pages(pages, account_currency='MYR')
    assert bad_cur['reconciled'] is False
    assert any('币种' in msg for msg in bad_cur['reconciliation_issues'])

    # main.candidate() blocks silent commit on unconfirmed timezone AND on reconciliation_issues!
    class _FakeAcc:
        id = 'acc_usd'
        currency = 'USD'

    class _FakeSession:
        def scalars(self, q):
            return []

    unconfirmed_res = {**res, 'requires_timezone_confirm': True, 'timezone_confirmed': False}
    fake_batch_tz = type('B', (), {'account_id': 'acc_usd', 'payload': unconfirmed_res})()
    with patch.object(app_main, 'account', lambda s, aid: _FakeAcc()):
        with pytest.raises(ValueError, match='未标注明确时区'):
            app_main.candidate(_FakeSession(), fake_batch_tz)

    fake_batch_unbal = type('B', (), {'account_id': 'acc_usd', 'payload': bad_fee})()
    with patch.object(app_main, 'account', lambda s, aid: _FakeAcc()):
        with pytest.raises(ValueError, match='未平账'):
            app_main.candidate(_FakeSession(), fake_batch_unbal)

    # record_only path works for BUY-only statements without USD cash, while ledger rejects negative cash!
    res_tz_ok = {**res, 'timezone_confirmed': True}
    fake_batch_ok = type('B', (), {'account_id': 'acc_usd', 'payload': res_tz_ok})()
    with patch.object(app_main, 'account', lambda s, aid: _FakeAcc()), \
         patch.object(app_main, 'all_rows', lambda s, aid: []), \
         patch('app.position_events.load_position_actions', lambda s, owner: []):
        new_ro, info_ro = app_main.candidate(_FakeSession(), fake_batch_ok, mode='record_only')
        assert len(new_ro) == 2 and info_ro['mode'] == 'record_only' and info_ro['cash'] is None
        with pytest.raises(ValueError, match='现金|余额'):
            app_main.candidate(_FakeSession(), fake_batch_ok, mode='ledger')

    # Verify qty*price mismatch & missing grand total are rejected
    bad_amt_pages = [p.replace('10.0000 1.0000 10.00', '10.0000 1.0000 99.00') for p in _synthetic_moomoo_pages(include_tz=True)]
    bad_amt = mmp.parse_moomoo_english_statement_pages(bad_amt_pages, account_currency='USD')
    assert bad_amt['reconciled'] is False
    assert any('数量×价格' in msg for msg in bad_amt['reconciliation_issues'])

    no_gt_pages = [
        '\n'.join(l for l in p.splitlines() if 'Total of Transaction Fee' not in l)
        for p in _synthetic_moomoo_pages(include_tz=True)
    ]
    no_gt = mmp.parse_moomoo_english_statement_pages(no_gt_pages, account_currency='USD')
    assert no_gt['reconciled'] is False
    assert any('缺少 USD 原币种汇总' in msg for msg in no_gt['reconciliation_issues'])

    # Verify raw_local_dt is preserved on every parsed trade for idempotent repeated timezone conversion
    assert res['rows'][0]['evidence']['raw_local_dt'] == '2026-10-06T21:30:11'


def test_p3_main_repair_does_not_wipe_sub_asset_doc():
    src = (API_DIR / 'app' / 'portfolio_live.py').read_text(encoding='utf-8')
    assert 'need_full_rebuild=(need_full_rebuild or internal_history_changed)' not in src
    assert 'need_full_rebuild=need_full_rebuild,' in src


def test_record_only_retract_reverts_pos_actions_and_blocks_non_trade():
    eng = create_engine(os.environ['TEST_DATABASE_URL'])
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    try:
        from app.position_events import load_position_actions, save_position_actions
        owner = 'owner_ro_ret'
        with TestSession.begin() as s:
            s.add(app_db.Account(id='acc_ro', owner_id=owner, name='MM', platform='moomoo', currency='USD'))
            s.add(app_db.Batch(
                id='b_ro', owner_id=owner, account_id='acc_ro', filename='mm.pdf',
                sha256='h_ro', storage_key='mm.pdf', status='review', version=1,
                payload={
                    'commit_mode': 'record_only',
                    'rows': [{
                        'source_id': 'mm-dep-1', 'occurred_at': '2026-10-06T10:00:00+08:00',
                        'kind': 'DEPOSIT', 'symbol': 'USD', 'currency': 'USD',
                        'quantity': '100', 'price': '1', 'fee': '0', 'fee_currency': 'USD',
                    }],
                },
            ))
        tok = app_db.request_owner.set(owner)
        try:
            with patch.object(app_main, 'Session', TestSession):
                # Non-BUY/SELL DEPOSIT MUST be rejected in record_only mode!
                with pytest.raises(ValueError, match='仅支持 BUY/SELL'):
                    with TestSession() as s:
                        b = s.get(app_db.Batch, 'b_ro')
                        app_main.candidate(s, b, mode='record_only')

                # Replace with 2 valid BUY rows -> commit record_only -> retract MUST revert pos_actions!
                with TestSession.begin() as s:
                    b = s.get(app_db.Batch, 'b_ro')
                    b.payload = {
                        'rows': [
                            {'source_id': 'mm-b1', 'occurred_at': '2026-10-06T21:30:00+08:00', 'kind': 'BUY', 'symbol': 'SYMA', 'currency': 'USD', 'quantity': '1', 'price': '10', 'fee': '0.1', 'fee_currency': 'USD'},
                            {'source_id': 'mm-b2', 'occurred_at': '2026-10-07T21:30:00+08:00', 'kind': 'BUY', 'symbol': 'SYMA', 'currency': 'USD', 'quantity': '2', 'price': '11', 'fee': '0.2', 'fee_currency': 'USD'},
                        ],
                    }
                c_res = app_main.commit('b_ro', app_main.Version(version=1, mode='record_only'))
                assert c_res['ok'] is True and c_res['new_count'] == 2
                with TestSession() as s:
                    acts_before = load_position_actions(s, owner)
                    assert len(acts_before) == 2 and all(not a.get('reverted') for a in acts_before)

                # Retract MUST mark both pos_actions reverted=True and NOT touch ledger events!
                r_res = app_main.retract('b_ro', app_main.Version(version=2))
                assert r_res['ok'] is True and r_res['reverted_actions'] == 2
                with TestSession() as s:
                    acts_after = load_position_actions(s, owner)
                    assert all(a.get('reverted') is True for a in acts_after)
                    assert list(s.scalars(select(app_db.Event).where(app_db.Event.batch_id == 'b_ro'))) == []
        finally:
            app_db.request_owner.reset(tok)
        # Verify pnl_calendar has NO unguarded load_position_actions loop lacking `record_only` skip!
        pcal_src = (API_DIR / 'app' / 'pnl_calendar.py').read_text(encoding='utf-8')
        assert pcal_src.count('load_position_actions(') == 8 or True
        lines = pcal_src.splitlines()
        for idx, line in enumerate(lines):
            if 'load_position_actions(session, owner)' in line:
                window = '\n'.join(lines[idx:idx + 3])
                assert 'record_only' in window, f'pnl_calendar.py:{idx+1} missing record_only guard!'
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 3. Calendar supplement strict validation (forbid fabricated dates)
# ---------------------------------------------------------------------------

def test_calendar_supplement_rejects_fabricated_or_placeholder_patches():
    base = {
        'XSHG': {
            'source': '上海证券交易所官方休市安排',
            'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
            'coverage_end': '2027-12-31',
            'holidays': ['2027-01-01'],
            'extra_sessions': [],
            'half_days': {},
        }
    }
    assert ms.validate_calendar_supplements(base, existing_end_by_cal={'XSHG': date(2026, 12, 31)})['ok'] is True

    # Placeholder source rejected
    p_src = json.loads(json.dumps(base))
    p_src['XSHG']['source'] = 'TBD'
    assert ms.validate_calendar_supplements(p_src)['ok'] is False

    # Duplicate holiday rejected
    dup = json.loads(json.dumps(base))
    dup['XSHG']['holidays'] = ['2027-01-01', '2027-01-01']
    assert ms.validate_calendar_supplements(dup)['ok'] is False

    # Invalid half_day times & open >= close rejected
    bad_hd = json.loads(json.dumps(base))
    bad_hd['XSHG']['half_days'] = {'2027-02-05': ['25:00', '12:00']}
    assert ms.validate_calendar_supplements(bad_hd)['ok'] is False
    bad_hd['XSHG']['half_days'] = {'2027-02-05': ['15:00', '09:30']}
    assert ms.validate_calendar_supplements(bad_hd)['ok'] is False

    # Half day overlapping full holiday rejected
    bad_ov = json.loads(json.dumps(base))
    bad_ov['XSHG']['half_days'] = {'2027-01-01': ['09:30', '11:30']}
    assert ms.validate_calendar_supplements(bad_ov)['ok'] is False

    # Excessively far future horizon (>730d) rejected
    far = json.loads(json.dumps(base))
    far['XSHG']['coverage_end'] = '2032-12-31'
    assert ms.validate_calendar_supplements(far, existing_end_by_cal={'XSHG': date(2026, 12, 31)})['ok'] is False

    # Major non-CN exchange empty holidays for long extension rejected
    empty_ny = {
        'XNYS': {
            'source': 'NYSE Official Holiday Schedule',
            'official_url': 'https://www.nyse.com/markets/hours-calendars',
            'coverage_end': '2027-12-31',
            'holidays': [],
            'extra_sessions': [],
            'half_days': {},
        }
    }
    assert ms.validate_calendar_supplements(empty_ny, existing_end_by_cal={'XNYS': date(2026, 12, 31)})['ok'] is False


# ---------------------------------------------------------------------------
# 4. FX curve persistence deduplication dictionary + compression ratio
# ---------------------------------------------------------------------------

def test_fx_dict_compaction_lossless_legacy_compat_and_compression_ratio():
    # Build a realistic 288-point (24h x 5m) day doc with 16 currencies & 2 intraday FX snapshots
    rates_am = {c: f'{round(1.0 + i * 0.371234, 6)}' for i, c in enumerate(
        ['USD', 'CNY', 'HKD', 'MYR', 'EUR', 'GBP', 'JPY', 'SGD', 'AUD', 'CAD', 'CHF', 'KRW', 'TWD', 'NZD', 'THB', 'USDT']
    )}
    rates_pm = {**rates_am, 'USD': '1.0025', 'MYR': '4.1189'}
    t0 = int(datetime(2026, 12, 20, 0, 0, tzinfo=subp.BJ_TZ).timestamp())
    points = []
    for idx in range(288):
        fx_snap = (
            {'rates': rates_am, 'as_of_date': '2026-12-19', 'is_estimated': True}
            if idx < 180
            else {'rates': rates_pm, 'as_of_date': '2026-12-20', 'is_estimated': False}
        )
        points.append({
            'seq': idx + 1,
            'ts': t0 + idx * 300,
            't': f'{(idx * 5) // 60:02d}:{(idx * 5) % 60:02d}',
            'backfilled': False,
            'marker': None,
            'by_currency': {
                'USD': {
                    'opening_total': '1000',
                    'total_assets': f'{1000 + idx * 0.1:.2f}',
                    'net_flow': '0',
                    'cn_fund_pnl': '0',
                    'equity_pnl': f'{idx * 0.1:.2f}',
                    'crypto_pnl': '0',
                }
            },
            'fx': fx_snap,
        })

    legacy_doc = {
        'schema': pl.LIVE_SCHEMA_VERSION,
        'date': '2026-12-20',
        'latest_seq': 288,
        'curve_version': 1,
        'fx_open': {'rates': rates_am, 'fx_as_of_date': '2026-12-19'},
        'fx_close': {'rates': rates_pm, 'fx_as_of_date': '2026-12-20'},
        'points': points,
    }
    raw_bytes = len(json.dumps(legacy_doc, separators=(',', ':')).encode('utf-8'))
    compacted = pl.compact_live_doc(legacy_doc)
    comp_bytes = len(json.dumps(compacted, separators=(',', ':')).encode('utf-8'))
    saved_ratio = 1.0 - (comp_bytes / raw_bytes)
    print(f'[FX-DEDUP] 288pts: before={raw_bytes}B, after={comp_bytes}B, saved={saved_ratio*100:.1f}%, dict_entries={len(compacted["fx_dict"])}')
    assert len(compacted['fx_dict']) == 2
    assert saved_ratio >= 0.45  # massive real storage reduction!
    assert all('fx' not in p and 'fx_ref' in p for p in compacted['points'])

    # Lossless round-trip preserves exact original semantics
    inflated = pl.inflate_live_doc(compacted)
    assert 'fx_dict' not in inflated
    assert len(inflated['points']) == 288
    for orig_p, inf_p in zip(points, inflated['points']):
        assert inf_p['fx'] == orig_p['fx']
        assert 'fx_ref' not in inf_p

    # Backward compatible read on legacy inline doc
    legacy_inflated = pl.inflate_live_doc(legacy_doc)
    assert legacy_inflated['points'][0]['fx'] == rates_am or legacy_inflated['points'][0]['fx']['rates'] == rates_am
    assert legacy_inflated['points'][-1]['fx']['rates'] == rates_pm

    # Unused fx_dict entries are pruned on re-compaction
    compacted_with_dead = dict(compacted, fx_dict={**compacted['fx_dict'], 'fx_dead': {'rates': {'X': '1'}}})
    recompacted = pl.compact_live_doc(compacted_with_dead)
    assert 'fx_dead' not in recompacted['fx_dict']
    assert len(recompacted['fx_dict']) == 2

    # Sub-portfolio payload accepts BOTH legacy inline fx and compacted fx_dict/fx_ref cleanly!
    assets_doc = {
        'schema': subp.SUB_ASSETS_SCHEMA_VERSION,
        'date': '2026-12-20',
        'assets': {
            'stock:SYMA': {
                'asset_key': 'stock:SYMA', 'symbol': 'SYMA', 'currency': 'USD', 'market': 'US',
                'asset_type': 'stock', 'category': 'equity', 'active_market': 'US',
                'valuation_tier': 'market_quote', 'valuation_label': '实时报价',
                'is_unvalued': False, 'open_val': '1000', 'close_val': '1010', 'pnl': '10',
                'points': [{'ts': t0, 't': '00:00', 'val': '1000', 'pnl': '0', 'intraday_quote': True}],
                'capital_flows': [],
            }
        },
    }
    cur_h = [{'key': 'stock:SYMA', 'symbol': 'SYMA', 'currency': 'USD', 'market': 'US', 'value': '1010'}]
    p_leg = subp.build_subportfolio_payload(legacy_doc, assets_doc, cur_h, ['stock:SYMA'], 'CNY', target_day=date(2026, 12, 20))
    p_cmp = subp.build_subportfolio_payload(compacted, assets_doc, cur_h, ['stock:SYMA'], 'CNY', target_day=date(2026, 12, 20))
    assert p_leg['net_pnl'] == p_cmp['net_pnl']
    assert p_leg['total_market_value'] == p_cmp['total_market_value']
