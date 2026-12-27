"""Regression checks for snapshot and backfill consistency. Synthetic rows only."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_a1_period_review import PARAMS, _seed_sgov_month_with_ledger, db, main, pnl_calendar
from test_m1a_r_rework import STRICT_LEDGER_CSV_OK, _make_draft, m1ar_env
from app import research_jobs as jobs
from app.analytics import backfill as bf

DAY = '2026-11-29'
SCOPE = dict(currency='USD', date_from=DAY, date_to=DAY, fetch_prices=False)


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    key = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', key)
    return key


def add_manual(owner):
    key = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.ManualSnapshot(
            id=key, owner_id=owner, account_id='synthetic', symbol='P0TEST',
            value=Decimal('10'), profit_kind='holding', asset_type='stock',
            market='US', market_symbol='P0TEST', note='', archived=False,
            as_of=datetime(2026, 11, 29, tzinfo=timezone.utc),
        ))
    return key


@pytest.mark.parametrize('endpoint', ['evidence', 'behavior'])
@pytest.mark.parametrize('change', ['ledger', 'manual'])
def test_frozen_summary_does_not_mix_with_live_rows(owner, endpoint, change):
    _seed_sgov_month_with_ledger(owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    sid = client.get('/api/analytics/coverage', params=PARAMS).json()['snapshot_id']
    params = dict(PARAMS, snapshot_id=sid)
    url = '/api/analytics/' + endpoint
    add_manual(str(uuid4()))
    assert client.get(url, params=params).status_code == 200
    if change == 'ledger':
        with db.Session.begin() as s:
            s.query(db.Event).filter_by(owner_id=owner).update({'active': 0})
            s.get(db.Setting, f'ledger:{owner}').value = {'n': 8}
    else:
        add_manual(owner)
    resp = client.get(url, params=params)
    assert resp.status_code == 409
    assert owner not in resp.text
    fresh = client.get('/api/analytics/coverage', params=PARAMS).json()['snapshot_id']
    assert client.get(url, params=dict(PARAMS, snapshot_id=fresh)).status_code == 200


def test_worker_rejects_manual_change_after_replay(owner):
    from app.analytics.price_evidence import PriceBarRecord

    job, _ = jobs.enqueue_analytics_backfill_job(owner, **SCOPE)
    _, claim = jobs.claim_research_job(job_id_filter=job.id)
    outcome = jobs.execute_analytics_backfill_chunk(claim)
    stamp = date.fromisoformat(DAY)
    sym = 'P0' + uuid4().hex[:8].upper()
    outcome.price_bar_writes = [PriceBarRecord(
        market='US', symbol=sym, trading_date=stamp, business_date_bj=stamp,
        price_basis='unadjusted_close', source='synthetic', close_price=Decimal('12'),
        currency='USD', available_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
    )]
    add_manual(owner)
    jobs.commit_research_job_chunk(claim, outcome)
    final = jobs.get_research_job(owner, job.id)
    assert final.status == 'failed' and final.error_code
    with db.Session() as s:
        assert s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', DAY)) is None
        assert s.query(db.HistoricalPriceBar).filter_by(symbol=sym).count() == 0


def test_consent_not_inherited_during_dedup(owner):
    prev = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date.fromisoformat(DAY),
        date_to=date.fromisoformat(DAY),
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    authorized, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        **SCOPE,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev['input_version'],
        confirmed_target_evidence_version=prev['target_evidence_version'],
        confirmation_token=prev['confirmation_token'],
    )
    ordinary, _ = jobs.enqueue_analytics_backfill_job(owner, **SCOPE)
    assert ordinary.id != authorized.id
    assert not ordinary.scope_payload['allow_overwrite_invalidated_fine']
    repeat, duplicate = jobs.enqueue_analytics_backfill_job(owner, **SCOPE)
    assert duplicate and repeat.id == ordinary.id


def test_explicit_replacement_preserves_points_and_remaining_gap(owner):
    _seed_sgov_month_with_ledger(owner)
    key = pnl_calendar.day_setting_key(owner, 'USD', DAY)
    with db.Session.begin() as s:
        row = s.get(db.Setting, key)
        fine = dict(row.value, points=[{'t': '09:30', 'pnl': '0'}], total_count=0, assets=[])
        row.value = fine
        bf.record_recalc_invalidation(s, owner, 'USD', date.fromisoformat(DAY), 'manual_edit',
                                      latest_date=date(2026, 11, 30))
    with db.Session.begin() as s:
        iv, _, _ = bf.compute_owner_input_version(s, owner)
        daily = dict(fine, granularity='daily_close', points=[], input_version=iv)
        assert bf.commit_backfill_shard(s, owner, 'USD', {DAY: daily})['written'] == 0
        assert s.get(db.Setting, key).value == fine
        assert bf.commit_backfill_shard(s, owner, 'USD', {DAY: daily},
                                        allow_overwrite_invalidated_fine=True)['written'] == 1
    with db.Session() as s:
        archived = s.get(db.Setting, key).value['superseded_fine_evidence']
        assert all(archived.get(k) == v for k, v in fine.items())
        assert any(m.earliest_affected_date == date(2026, 11, 30)
                   for m in bf._active_recalc_marks(s, owner, 'USD'))
    with db.Session.begin() as s:
        assert bf.commit_backfill_shard(s, owner, 'USD', {DAY: daily}, force=True)['written'] == 1
    with db.Session() as s:
        assert s.get(db.Setting, key).value['superseded_fine_evidence'] == archived


def test_manual_correction_invalidates_saved_month(owner):
    _seed_sgov_month_with_ledger(owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    with db.Session() as s:
        aid = s.query(db.Account).filter_by(owner_id=owner).one().id
    item = dict(account_id=aid, symbol='P0TEST', value='123', as_of='2026-11-29T13:00:00+08:00')
    assert client.get('/api/analytics/coverage', params=PARAMS).json()['status'] == 'complete'
    for val in ('123', '124'):
        payload = dict(request_id=str(uuid4()), items=[dict(item, value=val)])
        response = client.post('/api/manual-holdings/batch', json=payload)
        assert response.status_code == 200, response.text
        with db.Session() as s:
            item['expected_id'] = s.query(db.ManualSnapshot).filter_by(owner_id=owner).first().id
    cov = client.get('/api/analytics/coverage', params=PARAMS).json()
    assert cov['quality']['stale'] and not cov['quality']['reconciled']
    assert client.get('/api/analytics/coverage', params=dict(PARAMS, to='2026-11-28')).json()['status'] == 'complete'
    with db.Session() as s:
        assert bf._active_recalc_marks(s, owner, 'USD')


def test_split_revision_invalidates_exposed_month_only(owner):
    from test_a2_historical_backfill import _seed_bars
    _seed_sgov_month_with_ledger(owner)
    stamp = date(2026, 11, 18)
    params = dict(market='US', symbol='SGOV', start=stamp, end=stamp,
                  price_fn=lambda _: '100', source='test-' + uuid4().hex[:10])
    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            assert _seed_bars(s, **params)
        with db.Session() as s:
            assert not bf._active_recalc_marks(s, owner, 'USD')
        with db.Session.begin() as s:
            _seed_bars(s, **params, split_on={stamp: (Decimal(2), Decimal(1))})
        with db.Session() as s:
            assert any(m.earliest_affected_date == stamp for m in bf._active_recalc_marks(s, owner, 'USD'))
    finally:
        db.request_owner.reset(tok)


def test_direct_shard_never_accepts_superseded_manual_revision(owner):
    with db.Session() as s:
        iv, lv, _ = bf.compute_owner_input_version(s, owner)
    add_manual(owner)
    doc = dict(schema=3, calculation_version=2, date=DAY, currency='USD', granularity='daily_close',
               ledger_version=lv, input_version=iv, status='final', opening_total='1', closing_total='1',
               net_flow='0', net_pnl='0', pnl='0', total_count=0, assets=[], missing_count=0)
    with db.Session.begin() as s:
        result = bf.commit_backfill_shard(s, owner, 'USD', {DAY: doc}, force=True)
        assert not result.get('written')
    with db.Session() as s:
        assert s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', DAY)) is None


def test_fx_revision_only_marks_changed_calendar_currency(owner):
    from app import fx
    from test_h5_research_jobs import sample

    stamp = date(2016, 11, 29)
    snap = sample(stamp)
    with db.Session.begin() as s:
        for cur in ('CNY', 'USD'):
            s.add(db.Setting(key=pnl_calendar.day_setting_key(owner, cur, stamp.isoformat()),
                             value={'date': stamp.isoformat(), 'currency': cur, 'schema': 3}))
    for _ in range(2):
        with db.Session.begin() as s:
            fx.save_historical_fx_day(s, stamp, snap)
    with db.Session() as s:
        assert not bf._active_recalc_marks(s, owner, 'CNY')
    with db.Session.begin() as s:
        fx.save_historical_fx_day(s, stamp, dict(snap, rates={'USD': '1', 'CNY': '7.15'}))
    with db.Session() as s:
        assert any(m.earliest_affected_date == stamp for m in bf._active_recalc_marks(s, owner, 'CNY'))
        assert not bf._active_recalc_marks(s, owner, 'USD')


def test_commit_and_retract_invalidate_existing_history(m1ar_env):
    client, sessions, identity = m1ar_env
    stamp = date(2026, 10, 6)
    with sessions.begin() as s:
        s.add(db.Setting(key=pnl_calendar.day_setting_key(identity, 'USD', stamp.isoformat()),
                         value={'schema': 3, 'currency': 'USD', 'date': stamp.isoformat(), 'status': 'final'}))
    url, _, body = _make_draft(client, STRICT_LEDGER_CSV_OK, mode='ledger')
    result = client.post(url, json=body)
    assert result.status_code == 200
    with sessions.begin() as s:
        marks = bf._active_recalc_marks(s, identity, 'USD')
        assert any(m.earliest_affected_date == stamp for m in marks)
        for m in marks:
            m.resolved_at = db.now()
    group = result.json()['commit_group_id']
    assert client.post(f'/api/ingestion/commit-groups/{group}/retract', json={}).status_code == 200
    with sessions() as s:
        assert any(m.earliest_affected_date == stamp for m in bf._active_recalc_marks(s, identity, 'USD'))
        assert not bf._active_recalc_marks(s, identity, 'CNY')
