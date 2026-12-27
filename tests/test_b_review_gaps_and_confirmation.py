"""Regression tests for Section 2 (B2.1 - B2.3): review gap diagnostics, Beijing day boundary,
and trial-bound backfill confirmation & version/evidence fencing. Synthetic data only.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from test_a1_period_review import _seed_sgov_month_with_ledger, db, main, pnl_calendar
from test_a2_historical_backfill import _seed_bars
from app import research_jobs as jobs
from app.analytics import backfill as bf
from app.ingestion.models import ImportSource

BJ_TZ = ZoneInfo('Asia/Shanghai')


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    key = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', key)
    return key


def _add_manual(owner: str, symbol: str = 'B2TEST', value: str = '10') -> str:
    key = str(uuid4())
    with db.Session.begin() as s:
        s.add(
            db.ManualSnapshot(
                id=key,
                owner_id=owner,
                account_id='synthetic',
                symbol=symbol,
                value=Decimal(value),
                profit_kind='holding',
                asset_type='stock',
                market='US',
                market_symbol=symbol,
                note='',
                archived=False,
                as_of=datetime(2026, 11, 29, tzinfo=timezone.utc),
            )
        )
    return key


def _seed_day_doc(owner: str, currency: str, iso_day: str, doc: dict) -> None:
    with db.Session.begin() as s:
        s.add(db.Setting(key=pnl_calendar.day_setting_key(owner, currency, iso_day), value=doc))


# ---------------------------------------------------------------------------
# B2.1: Unreconciled / partial range reason codes & single-day 422 guard
# ---------------------------------------------------------------------------


def test_b21_partial_range_returns_incomplete_reason_and_single_day_422(owner):
    _seed_sgov_month_with_ledger(owner)
    # Remove several days so the range is 9/27 style partial/unreconciled
    with db.Session.begin() as s:
        for d in range(10, 28):
            k = pnl_calendar.day_setting_key(owner, 'USD', f'2026-11-{d:02d}')
            row = s.get(db.Setting, k)
            if row is not None:
                s.delete(row)

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    rev = client.get(
        '/api/analytics/review',
        params={'from': '2026-11-01', 'to': '2026-11-27', 'currency': 'USD', 'granularity': 'month'},
    )
    assert rev.status_code == 200, rev.text
    body = rev.json()
    perf = body['data']['performance']
    assert perf['risk_metrics']['available'] is False
    assert perf['risk_metrics']['reason_code'] == 'incomplete_or_unreconciled_range'
    assert perf['twr_reason_code'] == 'incomplete_or_unreconciled_range'
    assert perf['drawdown']['reason_code'] == 'incomplete_or_unreconciled_range'

    # Single-day review still returns 422
    single = client.get(
        '/api/analytics/review',
        params={'from': '2026-11-01', 'to': '2026-11-01', 'currency': 'USD', 'granularity': 'custom'},
    )
    assert single.status_code == 422


# ---------------------------------------------------------------------------
# B2.2: Beijing day boundary, future exclusion, intraday / fund pending / closed / unknown
# ---------------------------------------------------------------------------


def test_b22_coverage_day_boundary_future_excluded_and_today_states(owner, monkeypatch):
    # Case 1: US intraday (2026-12-28 23:00 BJ = 10:00 ET Monday, US market open)
    fixed_now = datetime(2026, 12, 28, 23, 0, 0, tzinfo=BJ_TZ)
    monkeypatch.setattr(pnl_calendar, 'bj_now', lambda: fixed_now)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_now.date())

    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
    # Seed 2026-12-27 settled US doc so snapshot knows active market is US
    _seed_day_doc(
        owner,
        'USD',
        '2026-12-27',
        {
            'schema': 3,
            'calculation_version': 2,
            'ledger_version': 1,
            'date': '2026-12-27',
            'currency': 'USD',
            'status': 'final',
            'opening_total': '100',
            'closing_total': '101',
            'net_flow': '0',
            'net_pnl': '1',
            'pnl': '1',
            'unattributed_pnl': '0',
            'missing_count': 0,
            'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
            'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market': 'US', 'asset_type': 'stock', 'pnl': '1', 'status': 'ok'}],
        },
    )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    # Query includes 1 historical missing day (12-26), 1 covered (12-27), today (12-28), and 2 future days (12-29, 12-30)
    resp = client.get(
        '/api/analytics/coverage',
        params={'from': '2026-12-26', 'to': '2026-12-30', 'currency': 'USD'},
    )
    assert resp.status_code == 200, resp.text
    cov = resp.json()
    assert cov['today_bj'] == '2026-12-28'
    assert cov['as_of_bj'].startswith('2026-12-28T23:00:00')
    # Future days (12-29, 12-30) excluded from denominator!
    assert cov['coverage']['expected_days'] == 3
    assert cov['coverage']['covered_days'] == 1
    assert cov['data']['future_excluded_dates'] == ['2026-12-29', '2026-12-30']
    assert '2026-12-26' in cov['data']['historical_gap_dates']
    assert '2026-12-28' in cov['data']['today_pending_dates']
    gap_today = next(g for g in cov['data']['gaps'] if g['date'] == '2026-12-28')
    assert gap_today['day_phase'] == 'today'
    assert gap_today['settlement_state'] == 'intraday'
    assert 'market_intraday:US' in gap_today['evidence_codes']


def test_b22_coverage_fund_pending_and_unknown_without_evidence(owner, monkeypatch):
    # Monday 2026-12-28 16:30 BJ -> CN equity closed, CN fund NAV pending publish (< 22:00 BJ)
    fixed_now = datetime(2026, 12, 28, 16, 30, 0, tzinfo=BJ_TZ)
    monkeypatch.setattr(pnl_calendar, 'bj_now', lambda: fixed_now)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_now.date())

    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
    _seed_day_doc(
        owner,
        'CNY',
        '2026-12-27',
        {
            'schema': 3,
            'calculation_version': 2,
            'ledger_version': 1,
            'date': '2026-12-27',
            'currency': 'CNY',
            'status': 'final',
            'opening_total': '100',
            'closing_total': '100',
            'net_flow': '0',
            'net_pnl': '0',
            'pnl': '0',
            'unattributed_pnl': '0',
            'missing_count': 0,
            'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
            'assets': [{'asset_key': 'fund:FUND_CN:CNY:000001', 'symbol': '000001', 'market': 'FUND_CN', 'asset_type': 'fund', 'pnl': '0', 'status': 'ok'}],
        },
    )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    cov_cny = client.get(
        '/api/analytics/coverage',
        params={'from': '2026-12-27', 'to': '2026-12-28', 'currency': 'CNY'},
    ).json()
    assert cov_cny['data']['today_pending_dates'] == ['2026-12-28']
    gap_cny = next(g for g in cov_cny['data']['gaps'] if g['date'] == '2026-12-28')
    assert gap_cny['settlement_state'] == 'pending_publish'
    assert 'fund_nav_pending_publish' in gap_cny['evidence_codes']

    # Currency with zero docs & zero market evidence must NOT guess intraday/closed
    cov_hkd = client.get(
        '/api/analytics/coverage',
        params={'from': '2026-12-28', 'to': '2026-12-28', 'currency': 'HKD'},
    ).json()
    assert cov_hkd['data']['today_pending_dates'] == []
    assert cov_hkd['data']['today_anomaly_dates'] == ['2026-12-28']
    gap_hkd = cov_hkd['data']['gaps'][0]
    assert gap_hkd['settlement_state'] == 'unknown'
    assert 'no_daily_doc_and_no_market_evidence' in gap_hkd['evidence_codes']


def test_b22_preview_diagnose_exposes_day_states_draft_clues_and_trial_truncation(owner):
    _seed_sgov_month_with_ledger(owner)
    # Seed a pending import draft clue (metadata only)
    with db.Session.begin() as s:
        s.add(
            ImportSource(
                id=str(uuid4()),
                owner_id=owner,
                filename='synthetic_nov_draft.csv',
                suffix='.csv',
                sha256='0' * 64,
                byte_size=128,
                storage_key='nonexistent/path/must_not_be_read.csv',
                currency_hint='USD',
                status='review',
            )
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # Strict read-only SQL guard
    def sql_ro(conn, cursor, statement, parameters, context, many):
        assert statement.strip().split()[0].upper() in {'SELECT', 'SHOW', 'SET', 'BEGIN'}

    event.listen(db.engine, 'before_cursor_execute', sql_ro)
    try:
        # 1. include_trial=False (diagnose only) -> exposes day_states & draft_clues, no confirmation_token
        diag = client.post(
            '/api/analytics/backfills/preview',
            json={'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD', 'include_trial': False},
        )
        assert diag.status_code == 200, diag.text
        ddata = diag.json()
        assert ddata['confirmation_token'] is None
        assert len(ddata['day_states']) == 30
        assert len(ddata['draft_clues']) == 1
        assert ddata['draft_clues'][0]['filename'] == 'synthetic_nov_draft.csv'
        assert '不代表' in ddata['draft_clues'][0]['note']

        # 2. include_trial=True over >60 unrecoverable days -> truncates trial_problem_days and reports total
        trial = client.post(
            '/api/analytics/backfills/preview',
            json={'from': '2026-08-01', 'to': '2026-11-15', 'currency': 'USD', 'include_trial': True},
        )
        assert trial.status_code == 200, trial.text
        tdata = trial.json()
        assert tdata['confirmation_token'] is not None
        assert tdata['target_evidence_version'].startswith('ev:')
        assert tdata['trial_problem_days_total'] > 60
        assert tdata['trial_problem_days_truncated'] is True
        assert len(tdata['trial_problem_days']) == 60
    finally:
        event.remove(db.engine, 'before_cursor_execute', sql_ro)


# ---------------------------------------------------------------------------
# B2.3: Confirmation contract (legacy compat, 422 missing, 409 stale/mismatch, worker fence)
# ---------------------------------------------------------------------------


def test_b23_http_confirmation_contract_422_409_and_valid_overwrite(owner):
    _seed_sgov_month_with_ledger(owner)
    day = '2026-11-29'
    key = pnl_calendar.day_setting_key(owner, 'USD', day)
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        fine = dict(row.value, points=[{'t': '09:30', 'pnl': '0'}])
        row.value = fine
        bf.record_recalc_invalidation(
            s, owner, 'USD', date.fromisoformat(day), 'manual_edit', latest_date=date(2026, 11, 30)
        )
        _seed_bars(
            s,
            market='US',
            symbol='SGOV',
            start=date(2026, 11, 25),
            end=date(2026, 11, 30),
            price_fn=lambda _: '100',
            source='b23-synth',
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. allow_overwrite_invalidated_fine=True WITHOUT credentials -> 422, zero jobs created
    r422 = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    )
    assert r422.status_code == 422
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner).count() == 0

    # 2. Preview with allow_overwrite_invalidated_fine=True, fetch_prices=False
    prev = client.post(
        '/api/analytics/backfills/preview',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'include_trial': True,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    )
    assert prev.status_code == 200, prev.text
    pdata = prev.json()

    # 3. Policy mismatch (flipping fetch_prices=True) -> 409, zero jobs created
    r409_policy = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': True,
            'confirmed_input_version': pdata['input_version'],
            'confirmed_target_evidence_version': pdata['target_evidence_version'],
            'confirmation_token': pdata['confirmation_token'],
        },
    )
    assert r409_policy.status_code == 409
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner).count() == 0

    # 4. Another window updates manual holdings after preview -> 409, zero jobs created
    _add_manual(owner, symbol='OTHERWIN', value='50')
    r409_stale_input = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': pdata['input_version'],
            'confirmed_target_evidence_version': pdata['target_evidence_version'],
            'confirmation_token': pdata['confirmation_token'],
        },
    )
    assert r409_stale_input.status_code == 409
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner).count() == 0

    # 5. Fresh preview, then target fine doc changes before enqueue -> 409 (target_evidence_version mismatch)
    prev2 = client.post(
        '/api/analytics/backfills/preview',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'include_trial': True,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    ).json()
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        row.value = dict(row.value, updated_at='2026-12-01T00:00:00+08:00')
    r409_ev = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev2['input_version'],
            'confirmed_target_evidence_version': prev2['target_evidence_version'],
            'confirmation_token': prev2['confirmation_token'],
        },
    )
    assert r409_ev.status_code == 409
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner).count() == 0

    # 6. Fresh preview + valid confirmation -> 202 and executes cleanly
    prev3 = client.post(
        '/api/analytics/backfills/preview',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'include_trial': True,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    ).json()
    r202 = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev3['input_version'],
            'confirmed_target_evidence_version': prev3['target_evidence_version'],
            'confirmation_token': prev3['confirmation_token'],
        },
    )
    assert r202.status_code == 202, r202.text
    job_id = r202.json()['id']
    assert jobs.run_research_job_once(job_id_filter=job_id)
    final_job = jobs.get_research_job(owner, job_id)
    assert final_job.status in {'succeeded', 'partial'}
    with db.Session() as s:
        updated_doc = s.get(db.Setting, key).value
        assert updated_doc['granularity'] == 'daily_close'
        assert isinstance(updated_doc.get('superseded_fine_evidence'), dict)


def test_b23_worker_fences_target_evidence_change_before_claim_and_commit(owner):
    _seed_sgov_month_with_ledger(owner)
    day = '2026-11-29'
    key = pnl_calendar.day_setting_key(owner, 'USD', day)
    with db.Session.begin() as s:
        bf.record_recalc_invalidation(
            s, owner, 'USD', date.fromisoformat(day), 'manual_edit', latest_date=date(2026, 11, 30)
        )

    prev = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(day),
        date_to=date.fromisoformat(day),
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    job, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
        confirmed_input_version=prev['input_version'],
        confirmed_target_evidence_version=prev['target_evidence_version'],
        confirmation_token=prev['confirmation_token'],
    )

    # Mutate target doc AFTER enqueue, BEFORE claim -> claim rejects with target_evidence_changed
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        row.value = dict(row.value, updated_at='2026-12-02T00:00:00+08:00')

    handled, claimed = jobs.claim_research_job(job_id_filter=job.id)
    assert handled is True and claimed is None
    failed_job = jobs.get_research_job(owner, job.id)
    assert failed_job.status == 'failed'
    assert failed_job.error_code == 'target_evidence_changed'


def test_b23_hmac_restart_force_binding_and_same_length_points_content_change(owner, monkeypatch):
    _seed_sgov_month_with_ledger(owner)
    day = '2026-11-29'
    key = pnl_calendar.day_setting_key(owner, 'USD', day)
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        row.value = dict(row.value, points=[{'t': '09:30', 'pnl': '0'}])
        bf.record_recalc_invalidation(
            s, owner, 'USD', date.fromisoformat(day), 'manual_edit', latest_date=date(2026, 11, 30)
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    prev = client.post(
        '/api/analytics/backfills/preview',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'include_trial': True,
            'force': False,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    ).json()
    assert prev['confirmation_token'].startswith('bfh1:')

    # 1. Flipping force=True with token issued for force=False -> 409, zero jobs created
    r_force = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'force': True,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev['input_version'],
            'confirmed_target_evidence_version': prev['target_evidence_version'],
            'confirmation_token': prev['confirmation_token'],
        },
    )
    assert r_force.status_code == 409

    # 2. Mutating points CONTENT with the SAME length -> full canonical JSON catches it -> 409
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        row.value = dict(row.value, points=[{'t': '09:30', 'pnl': '99.99'}])
    r_pts = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'force': False,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev['input_version'],
            'confirmed_target_evidence_version': prev['target_evidence_version'],
            'confirmation_token': prev['confirmation_token'],
        },
    )
    assert r_pts.status_code == 409

    # 3. Simulated process restart (new random HMAC key) invalidates prior token -> 409
    prev2 = client.post(
        '/api/analytics/backfills/preview',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'include_trial': True,
            'force': False,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
        },
    ).json()
    # 3a. Non-ASCII / malformed confirmation token must return 409 cleanly (no TypeError / 500)
    r_non_ascii = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'force': False,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev2['input_version'],
            'confirmed_target_evidence_version': prev2['target_evidence_version'],
            'confirmation_token': '非法凭据-非ASCII',
        },
    )
    assert r_non_ascii.status_code == 409

    # 3b. Unconfirmed ordinary backfill (allow_overwrite_invalidated_fine=False) remains compatible -> 202
    r_ordinary = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'fetch_prices': False,
        },
    )
    assert r_ordinary.status_code == 202, r_ordinary.text
    with db.Session.begin() as s:
        s.query(db.ResearchJob).filter_by(owner_id=owner).delete()

    monkeypatch.setattr(bf, '_CONFIRMATION_HMAC_KEY', b'z' * 32)
    r_restart = client.post(
        '/api/analytics/backfills',
        json={
            'from': day,
            'to': day,
            'currency': 'USD',
            'force': False,
            'allow_overwrite_invalidated_fine': True,
            'fetch_prices': False,
            'confirmed_input_version': prev2['input_version'],
            'confirmed_target_evidence_version': prev2['target_evidence_version'],
            'confirmation_token': prev2['confirmation_token'],
        },
    )
    assert r_restart.status_code == 409
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner).count() == 0


def test_b23_multichunk_cursor_chaining_with_unrecoverable_opening_and_reclaim_fence(owner):
    _seed_sgov_month_with_ledger(owner)
    with db.Session.begin() as s:
        bf.record_recalc_invalidation(
            s, owner, 'USD', date(2026, 11, 28), 'manual_edit', latest_date=date(2026, 11, 30)
        )
        _seed_bars(
            s,
            market='US',
            symbol='SGOV',
            start=date(2026, 11, 25),
            end=date(2026, 11, 30),
            price_fn=lambda _: '100',
            source='b23-mc',
        )

    # Range starts BEFORE first verifiable date (2026-10-31 is unrecoverable!) and spans 2 chunks
    d_from, d_to = '2026-10-31', '2026-11-30'
    prev = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(d_from),
        date_to=date.fromisoformat(d_to),
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    job, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=d_from,
        date_to=d_to,
        chunk_days=15,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
        confirmed_input_version=prev['input_version'],
        confirmed_target_evidence_version=prev['target_evidence_version'],
        confirmation_token=prev['confirmation_token'],
    )

    # Chunk 1 covers 2026-10-31..2026-11-14 (contains unrecoverable 10-31) -> MUST NOT false-positive!
    assert jobs.run_research_job_once(job_id_filter=job.id, max_chunks_per_run=1)
    mid = jobs.get_research_job(owner, job.id)
    assert mid.status == 'queued' and mid.cursor['chunks_done'] == 1
    assert mid.cursor.get('expected_target_evidence_version')

    # External mutation of a chunk-2 day BEFORE re-claim -> re-claim rejects with target_evidence_changed!
    k29 = pnl_calendar.day_setting_key(owner, 'USD', '2026-11-29')
    with db.Session.begin() as s:
        row = s.get(db.Setting, k29)
        row.value = dict(row.value, updated_at='2026-12-03T00:00:00+08:00')

    handled, claimed = jobs.claim_research_job(job_id_filter=job.id)
    assert handled is True and claimed is None
    failed = jobs.get_research_job(owner, job.id)
    assert failed.status == 'failed' and failed.error_code == 'target_evidence_changed'


def test_b23_legacy_queued_unconfirmed_overwrite_job_rejected_on_claim(owner):
    _seed_sgov_month_with_ledger(owner)
    day = '2026-11-29'
    with db.Session.begin() as s:
        iv, lv, _ = bf.compute_owner_input_version(s, owner)
        cur_now = db.now()
        legacy_job = db.ResearchJob(
            owner_id=owner,
            kind=jobs.KIND_ANALYTICS_BACKFILL,
            scope_key=f'USD:{day}..{day}|overwrite_fine=1|fetch_prices=0',
            scope_payload={
                'currency': 'USD',
                'from': day,
                'to': day,
                'chunk_days': 31,
                'force': False,
                'allow_overwrite_invalidated_fine': True,
                'fetch_prices': False,
            },
            input_version=iv,
            dedup_key=jobs.compute_dedup_key(owner, jobs.KIND_ANALYTICS_BACKFILL, 'legacy-unconfirmed', iv),
            status='queued',
            cursor={'next_date': day, 'total_days': 1, 'chunks_done': 0, 'total_chunks': 1},
            result_summary={},
            next_run_at=cur_now,
            attempts=0,
            max_attempts=3,
            ledger_version=lv,
            cancel_requested=False,
            created_at=cur_now,
            updated_at=cur_now,
        )
        s.add(legacy_job)
        s.flush()
        legacy_id = legacy_job.id

    handled, claimed = jobs.claim_research_job(job_id_filter=legacy_id)
    assert handled is True and claimed is None
    rejected = jobs.get_research_job(owner, legacy_id)
    assert rejected.status == 'failed'
    assert rejected.error_code == 'missing_confirmation_credentials'


def test_b23_ordinary_confirmed_isolated_from_unconfirmed_and_evidence_or_force_changes(owner):
    """Confirmed ordinary backfill (allow_overwrite_invalidated_fine=False) is isolated from unconfirmed legacy jobs,
    isolates force=True vs force=False, and never reuses a succeeded job after external target evidence changes.
    """
    _seed_sgov_month_with_ledger(owner)
    day = '2026-11-29'
    key = pnl_calendar.day_setting_key(owner, 'USD', day)

    # 1. Enqueue & succeed an UNCONFIRMED legacy ordinary job
    j_unconf, dup_u = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
    )
    assert dup_u is False
    assert jobs.run_research_job_once(job_id_filter=j_unconf.id) is True
    assert jobs.get_research_job(owner, j_unconf.id).status == 'succeeded'

    # 2. Confirmed ordinary job MUST NOT dedup onto the unconfirmed legacy succeeded job!
    prev_ord = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(day),
        date_to=date.fromisoformat(day),
        include_trial=True,
        force=False,
        allow_overwrite_invalidated_fine=False,
        fetch_prices=False,
    )
    j_conf, dup_c = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        force=False,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
        confirmed_input_version=prev_ord['input_version'],
        confirmed_target_evidence_version=prev_ord['target_evidence_version'],
        confirmation_token=prev_ord['confirmation_token'],
    )
    assert dup_c is False
    assert j_conf.id != j_unconf.id
    assert jobs.run_research_job_once(job_id_filter=j_conf.id) is True
    assert jobs.get_research_job(owner, j_conf.id).status == 'succeeded'

    # 3. Same evidence + same policy (force=False) reuses succeeded j_conf
    j_conf_dup, dup_c2 = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        force=False,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
        confirmed_input_version=prev_ord['input_version'],
        confirmed_target_evidence_version=prev_ord['target_evidence_version'],
        confirmation_token=prev_ord['confirmation_token'],
    )
    assert dup_c2 is True and j_conf_dup.id == j_conf.id

    # 4. Confirmed force=True preview MUST NOT dedup onto force=False succeeded job!
    prev_force = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(day),
        date_to=date.fromisoformat(day),
        include_trial=True,
        force=True,
        allow_overwrite_invalidated_fine=False,
        fetch_prices=False,
    )
    j_force, dup_f = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        force=True,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
        confirmed_input_version=prev_force['input_version'],
        confirmed_target_evidence_version=prev_force['target_evidence_version'],
        confirmation_token=prev_force['confirmation_token'],
    )
    assert dup_f is False and j_force.id != j_conf.id

    # 5. External target evidence mutation -> fresh preview MUST NOT reuse old succeeded j_conf!
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        row.value = dict(row.value, updated_at='2026-12-05T00:00:00+08:00')
    prev_mut = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(day),
        date_to=date.fromisoformat(day),
        include_trial=True,
        force=False,
        allow_overwrite_invalidated_fine=False,
        fetch_prices=False,
    )
    assert prev_mut['target_evidence_version'] != prev_ord['target_evidence_version']
    j_mut, dup_m = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from=day,
        date_to=day,
        force=False,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
        confirmed_input_version=prev_mut['input_version'],
        confirmed_target_evidence_version=prev_mut['target_evidence_version'],
        confirmation_token=prev_mut['confirmation_token'],
    )
    assert dup_m is False and j_mut.id != j_conf.id
