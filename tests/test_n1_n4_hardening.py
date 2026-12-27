"""Targeted synthetic regression tests for N1–N4 hardening items ①–⑩.

Strictly offline, synthetic-only fixtures (no real statements, no .env, no external network).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import (
    db,
    main,
    news_events as ne,
    news_exposure as nexp,
    news_sources as ns,
    pnl_calendar as pcal,
    research_jobs as rj,
    research_profiles as rp,
)
from app.outbound_http import OutboundHttpError
from app.sec_client import SEC_SOURCE


@pytest.fixture(scope='module', autouse=True)
def ensure_public_schema_tables():
    """Ensure `public` tables exist (DDL only, zero rows written) so `to_regclass('public.research_events')` passes."""
    db.Base.metadata.create_all(db.engine)


@pytest.fixture(autouse=True)
def isolated_test_schema(ensure_public_schema_tables):
    """Run each test in this file inside its own disposable PostgreSQL schema.

    Guarantees zero residual public events, SEC filings, or macro calendar items leak into
    `public` or affect sibling suites (`test_n1_news_events.py`, `test_n2_sec_filings.py`,
    `test_n3_exposure_and_review.py`, etc.) while keeping `to_regclass('public.research_events')`
    functional and avoiding any truncation of shared tables.
    """
    schema = f't_n1n4_{uuid4().hex[:12]}'

    def _apply_search_path(dbapi_conn, *_args):
        cur = dbapi_conn.cursor()
        try:
            cur.execute(f'SET search_path TO {schema}')
        finally:
            cur.close()
        if not getattr(dbapi_conn, 'autocommit', False):
            dbapi_conn.commit()

    with db.engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        conn.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        db.Base.metadata.create_all(conn, checkfirst=False)

    db.engine.dispose()
    event.listen(db.engine, 'connect', _apply_search_path)
    event.listen(db.engine, 'checkout', _apply_search_path)
    try:
        yield schema
    finally:
        event.remove(db.engine, 'connect', _apply_search_path)
        event.remove(db.engine, 'checkout', _apply_search_path)
        db.engine.dispose()
        with db.engine.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        db.engine.dispose()


@pytest.fixture
def owner(monkeypatch, isolated_test_schema):
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


@pytest.fixture(autouse=True)
def block_all_outbound_http(monkeypatch):
    orig_send = httpx.Client.send

    def _guarded(self, req, *a, **kw):
        if req.url.host != 'testserver':
            raise AssertionError(f'Unexpected external network call in offline test: {req.url}')
        return orig_send(self, req, *a, **kw)

    monkeypatch.setattr(httpx.Client, 'send', _guarded)


def _seed_manual_holding_and_profile(
    session,
    *,
    owner_id: str,
    symbol: str,
    market: str,
    currency: str,
    asset_type: str,
    display_name: str,
    value: str = '10000',
    canonical_code: str | None = None,
    tags: list[str] | None = None,
    standard_exposures: list[str] | None = None,
) -> tuple[str, str]:
    """Create a synthetic account, manual holding, bound ResearchProfile and optional preferences."""
    acct_id = f'acct_{uuid4().hex[:10]}'
    as_of = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
    session.add(db.Account(id=acct_id, owner_id=owner_id, name=f'Acct {currency}', platform='Manual', currency=currency))
    session.add(
        db.ManualSnapshot(
            id=str(uuid4()),
            owner_id=owner_id,
            account_id=acct_id,
            symbol=symbol,
            value=Decimal(value),
            profit_kind='unspecified',
            asset_type=asset_type,
            market=market,
            market_symbol=symbol,
            note='',
            source_choice='manual',
            archived=False,
            as_of=as_of,
        )
    )
    asset_key = f'{asset_type}:{market}:{currency}:{symbol}'
    fs: dict[str, object] = {}
    if standard_exposures:
        fs['_standard_exposures'] = list(standard_exposures)
    prof = db.ResearchProfile(
        id=str(uuid4()),
        owner_id=owner_id,
        display_name=display_name,
        asset_type=asset_type,
        market=market,
        currency=currency,
        raw_symbol=symbol,
        canonical_code=canonical_code or symbol,
        provider_symbol=symbol,
        field_sources=fs,
        identity_status='confirmed',
        version=1,
    )
    session.add(prof)
    session.flush()
    session.add(
        db.ProfileBinding(
            id=str(uuid4()),
            owner_id=owner_id,
            profile_id=prof.id,
            asset_key=asset_key,
            raw_symbol=symbol,
            is_active=True,
            effective_from=as_of,
            reason='synthetic_seed',
        )
    )
    if tags:
        session.add(
            db.ProfilePreference(
                id=str(uuid4()),
                owner_id=owner_id,
                profile_id=prof.id,
                tags=list(tags),
                bookmarks=[],
            )
        )
    session.flush()
    return prof.id, asset_key


# ---------------------------------------------------------------------------
# ① Private profile name MUST NEVER leak into public news_items / research_events
# ---------------------------------------------------------------------------

def test_01_cn_fund_no_private_profile_name_leak_dual_owner(owner, monkeypatch):
    owner_a = owner
    owner_b = str(uuid4())
    fund_code = f'{int(uuid4().hex[:5], 16) % 899999 + 100000:06d}'
    private_name = f'OwnerA绝密家庭养老重仓_{uuid4().hex[:6]}'
    today_str = pcal.bj_today().isoformat()

    with db.Session.begin() as s:
        _pid, akey = _seed_manual_holding_and_profile(
            s,
            owner_id=owner_a,
            symbol=fund_code,
            market='FUND_CN',
            currency='CNY',
            asset_type='fund',
            display_name=private_name,
        )

    payload_json = json.dumps({
        'TotalCount': 1,
        'Data': [
            {
                'ID': f'AN{uuid4().hex[:8]}',
                'TITLE': f'关于基金{fund_code}年度分红公告',
                'PUBLISHDATE': today_str,
                'URL': f'https://fundf10.eastmoney.com/jjgg_{fund_code}_detail_001.html',
            }
        ],
    })

    res = ns.refresh_cn_fund_disclosures(
        owner_a,
        fund_code,
        fetch_raw_fn=lambda _c, _p: payload_json,
    )
    assert res.ok is True
    assert res.ingested_items == 1

    # Public tables MUST contain ONLY public name (`公募基金 {code}`), NEVER Owner A's private profile name!
    with db.Session() as s:
        nis = list(s.scalars(select(db.NewsItem).where(db.NewsItem.entity_key == akey)))
        evs = list(s.scalars(select(db.ResearchEvent).where(db.ResearchEvent.subject_key == akey)))
        assert len(nis) == 1
        assert len(evs) == 1
        assert private_name not in nis[0].entity_name
        assert private_name not in evs[0].subject_name
        assert nis[0].entity_name == f'公募基金 {fund_code}'
        assert evs[0].subject_name == f'公募基金 {fund_code}'
        ev_id = evs[0].id

    # Owner B viewing public event list & detail sees zero private name leakage
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    monkeypatch.setenv('LOCAL_OWNER', owner_b)
    b_det = client.get(f'/api/news/events/{ev_id}').json()
    assert private_name not in json.dumps(b_det, ensure_ascii=False)
    assert b_det['event']['subject_name'] == f'公募基金 {fund_code}'

    # Owner A's own private CN funds overview still shows Owner A's private profile name
    monkeypatch.setenv('LOCAL_OWNER', owner_a)
    a_ov = client.get('/api/news/cn-funds/overview').json()
    f_row = next(f for f in a_ov['funds'] if f['fund_code'] == fund_code)
    assert f_row['display_name'] == private_name


# ---------------------------------------------------------------------------
# ② SEC rebind/unbind watermark invalidation & stale job success/failure fencing
# ---------------------------------------------------------------------------

def test_02_sec_rebind_unbind_watermark_invalidation_and_stale_job_fencing(owner):
    sym = f'S2{uuid4().hex[:4].upper()}'
    cik_a = '0000320193'
    cik_b = '0000789019'
    t_base = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    with db.Session.begin() as s:
        prof_id, akey = _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=sym,
            market='US',
            currency='USD',
            asset_type='stock',
            display_name='Owner Private SEC Name',
        )
        live = {akey: {'symbol': sym, 'currency': 'USD', 'market': 'US', 'asset_type': 'stock', 'confirmed': True}}
        tok = db.request_owner.set(owner)
        try:
            prev1 = rp.preview_sec_binding(
                s,
                prof_id,
                rp.SecBindingPreviewRequest(
                    version=1,
                    cik=cik_a,
                    entity_kind='issuer',
                    manual_entity_name='Alpha Official Corp.',
                    allow_network=False,
                ),
            )
            conf1 = rp.confirm_sec_binding(
                s,
                prof_id,
                rp.SecBindingConfirmRequest(
                    version=1,
                    cik=cik_a,
                    entity_kind='issuer',
                    entity_name='Alpha Official Corp.',
                    preview_token=prev1['preview_token'],
                    source='manual_cik',
                ),
                live,
            )
            v_after_c1 = conf1['version']
            bv1 = conf1['profile']['sec_binding']['binding_version']
        finally:
            db.request_owner.reset(tok)

    def _make_sec_payload(cik10: str, name: str, filing_d: str, acc_tail: str) -> dict:
        return {
            'cik': cik10,
            'name': name,
            'tickers': [sym],
            'exchanges': ['Nasdaq'],
            'filings': {
                'recent': {
                    'accessionNumber': [f'{cik10}-26-{acc_tail}'],
                    'form': ['8-K'],
                    'filingDate': [filing_d],
                    'acceptanceDateTime': [f'{filing_d}T16:30:00.000Z'],
                    'primaryDocument': ['filing.htm'],
                    'primaryDocDescription': ['Current Report'],
                }
            },
        }

    # 1. Initial refresh for bv1 -> full 90-day window & stores binding_version=bv1
    j1, _ = rj.enqueue_sec_filings_refresh_job(owner, profile_id=prof_id, lookback_days=90, overlap_days=7, clock=lambda: t_base)
    assert j1.scope_payload['binding_version'] == bv1
    assert j1.scope_payload['entity_name'] == 'Alpha Official Corp.'  # Never private display_name!
    rj.run_research_job_once(
        job_id_filter=j1.id,
        fetch_sec_fn=lambda c: _make_sec_payload(c, 'Alpha Official Corp.', '2026-12-10', f'{int(uuid4().hex[:6], 16) % 900000 + 100000:06d}'),
        clock=lambda: t_base,
    )
    j1_done = rj.get_research_job(owner, j1.id)
    assert j1_done is not None and j1_done.status == 'succeeded'
    assert j1_done.result_summary['window_from'] == (t_base.date() - timedelta(days=90)).isoformat()

    # 2. Enqueue & claim j2 on bv1; BEFORE commit, clear & rebind to the EXACT SAME CIK (bv2)!
    j2, _ = rj.enqueue_sec_filings_refresh_job(owner, profile_id=prof_id, lookback_days=90, overlap_days=7, force=True, clock=lambda: t_base + timedelta(hours=1))
    handled, claimed2 = rj.claim_research_job(job_id_filter=j2.id, clock=lambda: t_base + timedelta(hours=1))
    assert handled is False and claimed2 is not None
    outcome2 = rj.execute_sec_filings_chunk(
        claimed2,
        fetch_submissions_fn=lambda c: _make_sec_payload(c, 'Alpha Official Corp.', '2026-12-15', '112233'),
        clock=lambda: t_base + timedelta(hours=1),
    )

    with db.Session.begin() as s:
        tok = db.request_owner.set(owner)
        try:
            clr = rp.clear_sec_binding(s, prof_id, rp.SecBindingClearRequest(version=v_after_c1), live)
            v_after_clr = clr['version']
            prev_same = rp.preview_sec_binding(
                s,
                prof_id,
                rp.SecBindingPreviewRequest(
                    version=v_after_clr,
                    cik=cik_a,
                    entity_kind='issuer',
                    manual_entity_name='Alpha Official Corp.',
                    allow_network=False,
                ),
            )
            conf_same = rp.confirm_sec_binding(
                s,
                prof_id,
                rp.SecBindingConfirmRequest(
                    version=v_after_clr,
                    cik=cik_a,
                    entity_kind='issuer',
                    entity_name='Alpha Official Corp.',
                    preview_token=prev_same['preview_token'],
                    source='manual_cik',
                ),
                live,
            )
            v_after_same = conf_same['version']
            bv2 = conf_same['profile']['sec_binding']['binding_version']
            assert bv2 > bv1
        finally:
            db.request_owner.reset(tok)

    # Verify watermark was invalidated on clear/rebind even for same CIK!
    with db.Session() as s:
        st_mid = s.scalar(
            select(db.ProfileRefreshState).where(
                db.ProfileRefreshState.owner_id == owner,
                db.ProfileRefreshState.profile_id == prof_id,
                db.ProfileRefreshState.source == SEC_SOURCE,
            )
        )
        assert st_mid is not None
        assert st_mid.status == 'never_refreshed'
        assert st_mid.last_success_at is None
        assert st_mid.coverage_from is None
        assert st_mid.coverage_to is None

    # Stale j2 (bv1) commit MUST be fenced even though CIK is identical!
    st2, _ = rj.commit_research_job_chunk(claimed2, outcome2, clock=lambda: t_base + timedelta(hours=1))
    assert st2 == 'sec_binding_changed'
    j2_after = rj.get_research_job(owner, j2.id)
    assert j2_after is not None and j2_after.status == 'failed' and j2_after.error_code == 'sec_binding_changed'

    # 3. Stale job FAILURE write MUST also be fenced after rebind to new CIK B!
    j3, _ = rj.enqueue_sec_filings_refresh_job(owner, profile_id=prof_id, lookback_days=90, overlap_days=7, force=True, clock=lambda: t_base + timedelta(hours=2))
    handled3, claimed3 = rj.claim_research_job(job_id_filter=j3.id, clock=lambda: t_base + timedelta(hours=2))
    assert handled3 is False and claimed3 is not None

    def _fail_sec(_c):
        raise OutboundHttpError(domain='sec', kind='timeout', safe_message='SEC timeout', retryable=True)

    outcome3 = rj.execute_sec_filings_chunk(claimed3, fetch_submissions_fn=_fail_sec, clock=lambda: t_base + timedelta(hours=2))
    assert outcome3.sec_failure is not None

    # Rebind to CIK B before j3 commits its failure!
    with db.Session.begin() as s:
        tok = db.request_owner.set(owner)
        try:
            prev_b = rp.preview_sec_binding(
                s,
                prof_id,
                rp.SecBindingPreviewRequest(
                    version=v_after_same,
                    cik=cik_b,
                    entity_kind='issuer',
                    manual_entity_name='Beta Official Corp.',
                    allow_network=False,
                ),
            )
            conf_b = rp.confirm_sec_binding(
                s,
                prof_id,
                rp.SecBindingConfirmRequest(
                    version=v_after_same,
                    cik=cik_b,
                    entity_kind='issuer',
                    entity_name='Beta Official Corp.',
                    preview_token=prev_b['preview_token'],
                    source='manual_cik',
                ),
                live,
            )
            bv3 = conf_b['profile']['sec_binding']['binding_version']
            assert bv3 > bv2
        finally:
            db.request_owner.reset(tok)

    st3, _ = rj.commit_research_job_chunk(claimed3, outcome3, clock=lambda: t_base + timedelta(hours=2))
    assert st3 == 'sec_binding_changed'
    # New binding's refresh state MUST remain 'never_refreshed' (NOT polluted with 'failed')!
    with db.Session() as s:
        st_b = s.scalar(
            select(db.ProfileRefreshState).where(
                db.ProfileRefreshState.owner_id == owner,
                db.ProfileRefreshState.profile_id == prof_id,
                db.ProfileRefreshState.source == SEC_SOURCE,
            )
        )
        assert st_b is not None and st_b.status == 'never_refreshed' and st_b.failure_reason is None

    # 4. New subject (CIK B) first refresh MUST use full 90-day lookback window!
    t_run4 = t_base + timedelta(hours=3)
    j4, _ = rj.enqueue_sec_filings_refresh_job(owner, profile_id=prof_id, lookback_days=90, overlap_days=7, clock=lambda: t_run4)
    rj.run_research_job_once(
        job_id_filter=j4.id,
        fetch_sec_fn=lambda c: _make_sec_payload(c, 'Beta Official Corp.', '2026-11-01', '445566'),
        clock=lambda: t_run4,
    )
    j4_done = rj.get_research_job(owner, j4.id)
    assert j4_done is not None and j4_done.status == 'succeeded'
    assert j4_done.result_summary['window_from'] == (t_run4.date() - timedelta(days=90)).isoformat()


# ---------------------------------------------------------------------------
# ③ CN fund real pagination, partial/failure watermark guard & date anomaly protection
# ---------------------------------------------------------------------------

def test_03_cn_fund_real_pagination_partial_failure_watermark_guard_and_date_anomaly(owner):
    fund_code = f'{int(uuid4().hex[:5], 16) % 899999 + 100000:06d}'
    today_bj = pcal.bj_today()
    t_old = datetime.now(timezone.utc) - timedelta(days=3)
    t_old_from = t_old - timedelta(days=90)

    with db.Session.begin() as s:
        prof_id, _akey = _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=fund_code,
            market='FUND_CN',
            currency='CNY',
            asset_type='fund',
            display_name='Test CN Fund',
        )
        ne.record_profile_refresh_state(
            s,
            owner,
            prof_id,
            source='fundf10_cn',
            status='ok_no_new',
            last_success_at=t_old,
            coverage_from=t_old_from,
            coverage_to=t_old,
            watermark_payload={'coverage_complete': True},
        )

    def _make_page_rows(start_offset_days: int, count: int, *, include_anomalous: bool = False) -> list[dict]:
        rows = []
        for i in range(count):
            d = (today_bj - timedelta(days=start_offset_days + i)).isoformat()
            title = f'基金{fund_code}季度报告第{start_offset_days + i}期' if i == 0 else f'净值公告{start_offset_days + i}'
            rows.append({
                'ID': f'PG{fund_code}_{start_offset_days + i}',
                'TITLE': title,
                'PUBLISHDATE': d,
                'URL': f'https://fundf10.eastmoney.com/ann_{fund_code}_{start_offset_days + i}.html',
            })
        if include_anomalous:
            rows.extend([
                {'ID': 'ANOM1', 'TITLE': '未来分红公告', 'PUBLISHDATE': '2099-05-01'},
                {'ID': 'ANOM2', 'TITLE': '非法日期分红公告', 'PUBLISHDATE': '2026-02-30'},
                {'ID': 'ANOM3', 'TITLE': '过早日期分红公告', 'PUBLISHDATE': '1990-01-01'},
            ])
        return rows

    # Case A: Page 1 has 20 recent rows (day -1..-20, not reaching 90d), Page 2 fails -> partial coverage, watermark NOT advanced!
    def _fetch_fail_p2(_code: str, page_idx: int) -> str:
        if page_idx == 1:
            return json.dumps({'TotalCount': 60, 'Data': _make_page_rows(1, 20, include_anomalous=True)})
        raise OutboundHttpError(domain='market', kind='timeout', safe_message='page 2 timeout', retryable=True)

    r_fail = ns.refresh_cn_fund_disclosures(owner, fund_code, fetch_raw_fn=_fetch_fail_p2)
    assert r_fail.ok is False
    assert r_fail.partial_coverage is True
    assert r_fail.coverage_complete is False
    assert r_fail.watermark_advanced is False
    assert r_fail.pages_fetched == 1
    assert r_fail.anomalous_date_count == 3

    with db.Session() as s:
        st = s.scalar(
            select(db.ProfileRefreshState).where(
                db.ProfileRefreshState.owner_id == owner,
                db.ProfileRefreshState.profile_id == prof_id,
                db.ProfileRefreshState.source == 'fundf10_cn',
            )
        )
        assert st is not None
        assert st.status == 'failed'
        # Old success watermark MUST NOT be advanced!
        assert abs((st.last_success_at - t_old).total_seconds()) < 2
        assert abs((st.coverage_to - t_old).total_seconds()) < 2
        # Anomalous future/invalid dates MUST NOT be persisted!
        bad_nis = list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id.like(f'fundf10:{fund_code}:id:ANOM%'))))
        assert bad_nis == []

    # Frontend overview exposes partial_coverage & pages_fetched
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    ov = client.get('/api/news/cn-funds/overview').json()
    f_ov = next(f for f in ov['funds'] if f['fund_code'] == fund_code)
    assert f_ov['partial_coverage'] is True
    assert f_ov['pages_fetched'] == 1

    # Case B: Real 3-page pagination reaching 95 days ago (> 90d boundary) -> complete coverage & advances watermark!
    def _fetch_3_pages(_code: str, page_idx: int) -> str:
        if page_idx == 1:
            return json.dumps({'TotalCount': 50, 'Data': _make_page_rows(1, 20)})
        if page_idx == 2:
            return json.dumps({'TotalCount': 50, 'Data': _make_page_rows(30, 20)})
        return json.dumps({'TotalCount': 50, 'Data': _make_page_rows(90, 5)})

    r_ok = ns.refresh_cn_fund_disclosures(owner, fund_code, fetch_raw_fn=_fetch_3_pages)
    assert r_ok.ok is True
    assert r_ok.pages_fetched == 3
    assert r_ok.reached_boundary is True
    assert r_ok.coverage_complete is True
    assert r_ok.partial_coverage is False
    assert r_ok.watermark_advanced is True

    with db.Session() as s:
        st_ok = s.scalar(
            select(db.ProfileRefreshState).where(
                db.ProfileRefreshState.owner_id == owner,
                db.ProfileRefreshState.profile_id == prof_id,
                db.ProfileRefreshState.source == 'fundf10_cn',
            )
        )
        assert st_ok is not None
        assert st_ok.status == 'ok_with_events'
        assert st_ok.last_success_at > t_old


# ---------------------------------------------------------------------------
# ④ Macro calendar future schedule idempotency & genuine revision version append
# ---------------------------------------------------------------------------

def test_04_macro_calendar_future_schedule_idempotent_dedup_and_genuine_revision(owner, tmp_path, monkeypatch):
    ek = f'macro:cpi:2027-06-{uuid4().hex[:4]}'
    cal_file = tmp_path / 'macro_cal_test.json'
    base_doc = {
        'schema_version': 1,
        'updated_at': '2026-12-27T00:00:00Z',
        'maintenance_note': 'synthetic test',
        'events': [
            {
                'event_key': ek,
                'series': 'CPI',
                'title': 'Synthetic Future CPI Release',
                'source': 'BLS',
                'source_url': 'https://www.bls.gov/schedule/news_release/cpi.htm',
                'timezone': 'America/New_York',
                'scheduled_at': '2027-06-15T08:30:00-04:00',
                'published_at': None,
                'status': 'scheduled',
                'unit': '%',
                'standard_exposures': ['us_inflation'],
            }
        ],
    }
    cal_file.write_text(json.dumps(base_doc), encoding='utf-8')

    t1 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 26, 15, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(ns, 'now', lambda: t1)
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=cal_file)

    # Advance wall-clock `now()` by 5.5 hours and re-sync unchanged future schedule -> ZERO duplicate NewsItems!
    monkeypatch.setattr(ns, 'now', lambda: t2)
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=cal_file)

    with db.Session() as s:
        nis = list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id == ek).order_by(db.NewsItem.content_version.asc())))
        assert len(nis) == 1
        assert nis[0].content_version == 1
        v1_id = nis[0].id

    # Genuine reschedule -> appends content_version=2 superseding v1!
    base_doc['events'][0]['status'] = 'rescheduled'
    base_doc['events'][0]['original_scheduled_at'] = '2027-06-15T08:30:00-04:00'
    base_doc['events'][0]['scheduled_at'] = '2027-06-18T08:30:00-04:00'
    base_doc['events'][0]['reschedule_reason'] = 'Official calendar update'
    cal_file.write_text(json.dumps(base_doc), encoding='utf-8')

    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=cal_file)

    with db.Session() as s:
        nis2 = list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id == ek).order_by(db.NewsItem.content_version.asc())))
        assert len(nis2) == 2
        assert nis2[1].content_version == 2
        assert nis2[1].supersedes_item_id == v1_id

    # Metadata `updated_at` change ONLY (2026-11-01 -> 2026-11-02) with identical items MUST create ZERO new NewsItems!
    ek_a = f'macro:fomc:2027-07-{uuid4().hex[:4]}'
    ek_b = f'macro:pce:2027-07-{uuid4().hex[:4]}'
    meta_cal = tmp_path / 'macro_cal_meta_only.json'
    meta_doc = {
        'schema_version': 1,
        'updated_at': '2026-11-01T00:00:00Z',
        'maintenance_note': 'meta-only test',
        'events': [
            {
                'event_key': ek_a,
                'series': 'FOMC',
                'title': 'Synthetic Future FOMC',
                'source': 'Fed',
                'source_url': 'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm',
                'timezone': 'America/New_York',
                'scheduled_at': '2027-07-28T14:00:00-04:00',
                'published_at': None,
                'status': 'scheduled',
                'unit': '%',
                'standard_exposures': ['us_rates'],
            },
            {
                'event_key': ek_b,
                'series': 'PCE',
                'title': 'Synthetic Future PCE',
                'source': 'BEA',
                'source_url': 'https://www.bea.gov/news/schedule',
                'timezone': 'America/New_York',
                'scheduled_at': '2027-07-30T08:30:00-04:00',
                'published_at': None,
                'status': 'scheduled',
                'unit': '%',
                'standard_exposures': ['us_inflation'],
            },
        ],
    }
    meta_cal.write_text(json.dumps(meta_doc), encoding='utf-8')

    monkeypatch.setattr(ns, 'now', lambda: t1)
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=meta_cal)

    with db.Session() as s:
        items_before = list(
            s.scalars(select(db.NewsItem).where(db.NewsItem.external_id.in_([ek_a, ek_b])))
        )
        assert len(items_before) == 2
        for it in items_before:
            # Must use local first-observed timestamp (`t1`), NEVER fabricated 2025 or global updated_at!
            assert it.published_at == t1
            assert it.evidence_locator.get('timestamp_basis') == 'local_schedule_first_observed'
            assert it.evidence_locator.get('is_official_publish_time') is False

    # Change ONLY top-level metadata `updated_at` from 2026-11-01 to 2026-11-02 and advance clock!
    meta_doc['updated_at'] = '2026-11-02T00:00:00Z'
    meta_cal.write_text(json.dumps(meta_doc), encoding='utf-8')
    monkeypatch.setattr(ns, 'now', lambda: t2)
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=meta_cal)

    with db.Session() as s:
        items_after_meta = list(
            s.scalars(select(db.NewsItem).where(db.NewsItem.external_id.in_([ek_a, ek_b])))
        )
        assert len(items_after_meta) == 2  # Still 2, NOT 4!

    # Edit ONLY ek_a -> ek_a appends v2 while unchanged ek_b stays at v1 (total 3, not 4)!
    meta_doc['events'][0]['status'] = 'rescheduled'
    meta_doc['events'][0]['original_scheduled_at'] = '2027-07-28T14:00:00-04:00'
    meta_doc['events'][0]['scheduled_at'] = '2027-07-29T14:00:00-04:00'
    meta_cal.write_text(json.dumps(meta_doc), encoding='utf-8')
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=meta_cal)

    with db.Session() as s:
        a_rows = list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id == ek_a)))
        b_rows = list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id == ek_b)))
        assert len(a_rows) == 2
        assert len(b_rows) == 1

    # Premature future event claiming `status=published` & future value MUST NOT be written as real published!
    ek_fut = f'macro:cpi:2027-08-{uuid4().hex[:4]}'
    fut_cal = tmp_path / 'macro_cal_future_claim.json'
    fut_cal.write_text(
        json.dumps({
            'schema_version': 1,
            'updated_at': '2026-12-27T00:00:00Z',
            'events': [
                {
                    'event_key': ek_fut,
                    'series': 'CPI',
                    'title': 'Premature Future CPI Claim',
                    'source': 'BLS',
                    'source_url': 'https://www.bls.gov/schedule/news_release/cpi.htm',
                    'timezone': 'America/New_York',
                    'scheduled_at': '2027-08-15T08:30:00-04:00',
                    'published_at': '2027-08-15T08:30:00-04:00',
                    'status': 'published',
                    'first_release_value': '3.1',
                    'first_release_source_url': 'https://www.bls.gov/news.release/archives/cpi_08152027.htm',
                    'unit': '%',
                    'standard_exposures': ['us_inflation'],
                }
            ],
        }),
        encoding='utf-8',
    )
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s, calendar_path=fut_cal)

    with db.Session() as s:
        ev_fut = s.scalar(select(db.ResearchEvent).where(db.ResearchEvent.event_key == ek_fut))
        assert ev_fut is not None
        assert ev_fut.status == 'scheduled'
        assert ev_fut.occurred_at is None
        assert (ev_fut.payload or {}).get('value_records') == []

    # Direct reproduction: flipping ONLY `load_macro_calendar` metadata `updated_at` across all 8 default items keeps 8 -> 8!
    orig_load = ns.load_macro_calendar
    sv_def, _upd_def, note_def, def_items = orig_load()
    def_keys = [it.event_key for it in def_items]
    assert len(def_keys) == 8

    monkeypatch.setattr(ns, 'load_macro_calendar', lambda **_kw: (sv_def, '2026-11-01T00:00:00Z', note_def, def_items))
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s)
    with db.Session() as s:
        cnt_before = len(list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id.in_(def_keys)))))

    monkeypatch.setattr(ns, 'load_macro_calendar', lambda **_kw: (sv_def, '2026-11-02T00:00:00Z', note_def, def_items))
    with db.Session.begin() as s:
        ns.sync_macro_calendar_to_events(s)
    with db.Session() as s:
        cnt_after = len(list(s.scalars(select(db.NewsItem).where(db.NewsItem.external_id.in_(def_keys)))))
    assert cnt_after == cnt_before


# ---------------------------------------------------------------------------
# ⑤ news_exposure 200 unrelated + 1 relevant event (no 120-row pre-match truncation)
# ---------------------------------------------------------------------------

def test_05_news_exposure_200_unrelated_plus_1_relevant_no_truncation_and_has_more(owner):
    prefix = uuid4().hex[:6].upper()
    rel_sym = f'REL{prefix}'
    day_target = date(2026, 11, 12)
    rel_dt = datetime(2026, 11, 12, 14, 0, tzinfo=timezone.utc)  # Earlier than the 200 unrelated events!

    with db.Session.begin() as s:
        _pid, rel_key = _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=rel_sym,
            market='US',
            currency='USD',
            asset_type='stock',
            display_name='Relevant Test Co.',
            value='10000',
        )

        # Ingest 1 relevant event FIRST (earlier occurred_at)
        ni_rel, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'rel-{prefix}',
            canonical_url=f'https://www.sec.gov/Archives/edgar/data/100001/rel-{prefix}.htm',
            title=f'{rel_sym} Relevant 8-K',
            summary='Relevant event',
            published_at=rel_dt,
            evidence_locator={'form': '8-K'},
            entity_key=rel_key,
            entity_name='Relevant Test Co.',
        )
        ev_rel, _ = ne.upsert_research_event(
            s,
            event_key=f'ev-rel-{prefix}',
            subject_key=rel_key,
            subject_name='Relevant Test Co.',
            market='US',
            currency='USD',
            event_type='filing',
            title=f'{rel_sym} Relevant Filing',
            occurred_at=rel_dt,
            evidence_links=[(ni_rel.id, 'primary', True)],
        )
        rel_ev_id = ev_rel.id

        # Ingest 200 unrelated events with LATER timestamps (previously evicted rel_ev via .limit(120)!)
        for idx in range(200):
            u_sym = f'UNR{prefix}{idx:03d}'
            u_key = f'stock:US:USD:{u_sym}'
            u_dt = rel_dt + timedelta(minutes=idx + 1)
            ni_u = db.NewsItem(
                id=db.uid(),
                source='sec_edgar',
                external_id=f'unr-{prefix}-{idx}',
                content_version=1,
                canonical_url=f'https://www.sec.gov/Archives/edgar/data/999999/u{idx}.htm',
                title=f'{u_sym} Unrelated',
                summary='Unrelated',
                published_at=u_dt,
                fetched_at=u_dt,
                evidence_locator={'i': idx},
                parser_version='v1',
                content_sha256=f'{prefix}{idx:058d}'[:64],
                entity_key=u_key,
                entity_name=u_sym,
                correction_status='original',
                quality_status='passed',
                quality_issues=[],
                is_official=True,
                payload={},
            )
            s.add(ni_u)
            s.flush()
            ev_u = db.ResearchEvent(
                id=db.uid(),
                event_key=f'ev-unr-{prefix}-{idx}',
                subject_key=u_key,
                subject_name=u_sym,
                market='US',
                currency='USD',
                event_type='filing',
                title=f'{u_sym} Unrelated Filing',
                summary='Unrelated',
                occurred_at=u_dt,
                status='published',
                quality_status='passed',
                quality_issues=[],
                revision_count=0,
                latest_evidence_id=ni_u.id,
                tags=[],
                payload={},
            )
            s.add(ev_u)
            s.flush()
            s.add(
                db.ResearchEventEvidence(
                    id=db.uid(),
                    event_id=ev_u.id,
                    news_item_id=ni_u.id,
                    relation_type='primary',
                    is_primary=True,
                )
            )

    # 1. Unified paged collector finds the 1 relevant event across 201 candidates!
    with db.Session() as s:
        paged = nexp.collect_contemporaneous_event_markers_paged(
            s,
            owner,
            currency='USD',
            date_from=date(2026, 11, 10),
            date_to=date(2026, 11, 16),
            max_events=25,
            batch_size=50,
        )
        assert paged.total_matched == 1
        assert paged.has_more is False
        assert [m.event_id for m in paged.items] == [rel_ev_id]

    # 2. Weekly review + PnL calendar month & day endpoints all return the relevant event + total/has_more
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    rev_resp = client.get(
        '/api/analytics/review',
        params={'from': '2026-11-10', 'to': '2026-11-16', 'currency': 'USD', 'granularity': 'week'},
    )
    assert rev_resp.status_code == 200, rev_resp.text
    rev_data = rev_resp.json()['data']
    assert rev_data['contemporaneous_events_total'] == 1
    assert rev_data['contemporaneous_events_has_more'] is False
    assert [e['event_id'] for e in rev_data['contemporaneous_events']] == [rel_ev_id]

    cal_m = client.get('/api/calendar/month', params={'month': '2026-11', 'currency': 'USD', 'scope': 'currency'}).json()
    assert cal_m['contemporaneous_events_total'] == 1
    assert cal_m['contemporaneous_events_has_more'] is False
    all_month_ev_ids = [e['event_id'] for arr in cal_m['contemporaneous_events_by_date'].values() for e in arr]
    assert rel_ev_id in all_month_ev_ids

    cal_d = client.get('/api/calendar/day', params={'date': day_target.isoformat(), 'currency': 'USD', 'scope': 'currency'}).json()
    assert cal_d['contemporaneous_events_total'] == 1
    assert cal_d['contemporaneous_events_has_more'] is False
    assert [e['event_id'] for e in cal_d['contemporaneous_events']] == [rel_ev_id]

    # 3. Also test has_more=True when matched count exceeds max_events
    with db.Session.begin() as s:
        for k in range(3):
            dt_k = rel_dt + timedelta(hours=k + 1)
            ni_k, _ = ne.ingest_public_news_evidence(
                s,
                source='sec_edgar',
                external_id=f'rel-more-{prefix}-{k}',
                canonical_url=f'https://www.sec.gov/Archives/edgar/data/100001/more-{k}.htm',
                title=f'{rel_sym} Extra {k}',
                summary='Extra relevant',
                published_at=dt_k,
                evidence_locator={'k': k},
                entity_key=rel_key,
                entity_name='Relevant Test Co.',
            )
            ne.upsert_research_event(
                s,
                event_key=f'ev-rel-more-{prefix}-{k}',
                subject_key=rel_key,
                subject_name='Relevant Test Co.',
                market='US',
                currency='USD',
                event_type='filing',
                title=f'{rel_sym} Extra Filing {k}',
                occurred_at=dt_k,
                evidence_links=[(ni_k.id, 'primary', True)],
            )

    with db.Session() as s:
        paged_capped = nexp.collect_contemporaneous_event_markers_paged(
            s,
            owner,
            currency='USD',
            date_from=date(2026, 11, 10),
            date_to=date(2026, 11, 16),
            max_events=2,
            batch_size=50,
        )
        assert paged_capped.total_matched == 4
        assert paged_capped.has_more is True
        assert len(paged_capped.items) == 2


# ---------------------------------------------------------------------------
# ⑥ Event verification scoping (current subject+source only; separate historical verified vs latest failure)
# ---------------------------------------------------------------------------

def test_06_event_verification_strict_subject_source_scoping_and_separated_failure(owner):
    prefix = uuid4().hex[:6].upper()
    sym_a = f'V6A{prefix}'
    sym_b = f'V6B{prefix}'
    t_ok = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    with db.Session.begin() as s:
        p1_id, key_a = _seed_manual_holding_and_profile(
            s, owner_id=owner, symbol=sym_a, market='US', currency='USD', asset_type='stock', display_name='Subject A'
        )
        p2_id, _key_b = _seed_manual_holding_and_profile(
            s, owner_id=owner, symbol=sym_b, market='US', currency='USD', asset_type='stock', display_name='Subject B'
        )

        # P1 has sec_edgar OK + unrelated fundf10_cn FAILED; P2 has sec_edgar FAILED
        ne.record_profile_refresh_state(
            s, owner, p1_id, source='sec_edgar', status='ok_with_events',
            last_success_at=t_ok, coverage_from=t_ok - timedelta(days=90), coverage_to=t_ok,
        )
        ne.record_profile_refresh_state(
            s, owner, p1_id, source='fundf10_cn', status='failed', failure_reason='unrelated cn fund error',
        )
        ne.record_profile_refresh_state(
            s, owner, p2_id, source='sec_edgar', status='failed', failure_reason='unrelated profile B sec error',
        )

        # Event on Subject A (passed SEC evidence)
        ni_a, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'v6a-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/123456/a.htm',
            title='Subject A 10-Q',
            summary='Verified filing',
            published_at=t_ok,
            evidence_locator={'form': '10-Q'},
            entity_key=key_a,
            entity_name='Subject A',
        )
        ev_a, _ = ne.upsert_research_event(
            s,
            event_key=f'ev-v6a-{prefix}',
            subject_key=key_a,
            subject_name='Subject A',
            market='US',
            currency='USD',
            event_type='sec_10_q',
            title='Subject A 10-Q',
            occurred_at=t_ok,
            payload={'source': 'sec_edgar'},
            evidence_links=[(ni_a.id, 'primary', True)],
        )

        # Unmatched event (no owner profile matches)
        ni_z, _ = ne.ingest_public_news_evidence(
            s,
            source='social_rumor',
            external_id=f'v6z-{prefix}',
            canonical_url='https://example.org/rumor',
            title='Unmatched Rumor',
            summary='Unverified',
            published_at=t_ok,
            evidence_locator={'post': '1'},
            entity_key=f'stock:US:USD:ZZZ{prefix}',
            entity_name='Unmatched Z',
            is_official=False,
            payload={'is_rumor': True},
        )
        ev_z, _ = ne.upsert_research_event(
            s,
            event_key=f'ev-v6z-{prefix}',
            subject_key=f'stock:US:USD:ZZZ{prefix}',
            subject_name='Unmatched Z',
            market='US',
            currency='USD',
            event_type='rumor',
            title='Unmatched Rumor',
            occurred_at=t_ok,
            evidence_links=[(ni_z.id, 'primary', True)],
        )
        ev_a_id, ev_z_id = ev_a.id, ev_z.id

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # Case A: Unmatched event MUST NEVER pull P1 or P2's refresh failure!
    det_z = client.get(f'/api/news/events/{ev_z_id}').json()
    vz = det_z['verification_summary']
    assert vz['scoped_profile_ids'] == []
    assert vz['failure_reasons'] == []
    assert vz['latest_refresh_failed'] is False
    assert vz['status'] == 'unverified_rumor'

    # Case B: Event A on P1 excludes P1's unrelated fundf10_cn failure AND P2's sec_edgar failure!
    det_a1 = client.get(f'/api/news/events/{ev_a_id}').json()
    va1 = det_a1['verification_summary']
    assert va1['status'] == 'verified'
    assert va1['historical_verified'] is True
    assert va1['latest_refresh_failed'] is False
    assert va1['failure_reasons'] == []
    assert va1['scoped_profile_ids'] == [p1_id]

    # Case C: Now P1's OWN sec_edgar fails -> historical verified AND latest refresh failure shown separately!
    with db.Session.begin() as s:
        ne.record_profile_refresh_state(
            s, owner, p1_id, source='sec_edgar', status='failed', failure_reason='SEC HTTP 429 on P1',
        )

    det_a2 = client.get(f'/api/news/events/{ev_a_id}').json()
    va2 = det_a2['verification_summary']
    assert va2['status'] == 'verified'
    assert va2['historical_verified'] is True
    assert va2['latest_refresh_failed'] is True
    assert 'SEC HTTP 429 on P1' in va2['failure_reasons']
    assert va2['latest_failure_detail'] and 'SEC HTTP 429 on P1' in va2['latest_failure_detail']
    assert va2['last_success_at'] is not None


# ---------------------------------------------------------------------------
# ⑦ macro_calendar.json has zero fabricated values & validates per-period release URLs
# ---------------------------------------------------------------------------

def test_07_macro_calendar_clears_unverifiable_values_and_validates_per_period_sources(tmp_path):
    # 0. Strict official domain & per-series per-period release path checks!
    assert ns._validate_per_period_macro_url('https://example.org/not-a-release') is None
    assert ns._validate_per_period_macro_url('https://example.org/not-a-release', series='CPI') is None
    assert ns._validate_per_period_macro_url('https://www.bls.gov/cpi/', series='CPI') is None
    assert ns._validate_per_period_macro_url('https://www.bls.gov/news.release/empsit.nr0.htm', series='NFP') is None
    assert ns._validate_per_period_macro_url('https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm', series='FOMC') is None
    assert ns._validate_per_period_macro_url('https://www.bea.gov/data/personal-consumption-expenditures-price-index', series='PCE') is None
    # Cross-series & cross-institution URLs MUST be blocked!
    assert ns._validate_per_period_macro_url('https://www.bls.gov/news.release/archives/cpi_12102026.htm', series='NFP') is None
    assert ns._validate_per_period_macro_url('https://www.bls.gov/news.release/archives/empsit_12042026.htm', series='CPI') is None
    assert ns._validate_per_period_macro_url('https://www.federalreserve.gov/newsevents/pressreleases/monetary20261216a.htm', series='CPI') is None
    assert ns._validate_per_period_macro_url('https://www.bea.gov/news/2026/personal-income-and-outlays-november-2026', series='FOMC') is None
    # Genuine official per-period release URLs pass for their own series!
    assert ns._validate_per_period_macro_url('https://www.bls.gov/news.release/archives/cpi_12102026.htm', series='CPI') is not None
    assert ns._validate_per_period_macro_url('https://www.bls.gov/news.release/archives/empsit_12042026.htm', series='NFP') is not None
    assert ns._validate_per_period_macro_url('https://www.bea.gov/news/2026/personal-income-and-outlays-november-2026', series='PCE') is not None
    assert ns._validate_per_period_macro_url('https://www.federalreserve.gov/newsevents/pressreleases/monetary20261216a.htm', series='FOMC') is not None

    # 1. Default checked-in macro_calendar.json preserves all schedules; any published value MUST have verified per-period URL!
    _sv, _upd, _note, items = ns.load_macro_calendar()
    assert len(items) == 8
    assert {it.series for it in items} == {'FOMC', 'CPI', 'PCE', 'NFP'}
    published_items = [it for it in items if it.status == 'published']
    scheduled_items = [it for it in items if it.status != 'published']
    assert len(published_items) == 4
    assert len(scheduled_items) == 4
    for it in published_items:
        assert it.first_release_value is not None
        assert it.first_release_source_url is not None
        assert ns._validate_per_period_macro_url(it.first_release_source_url, series=it.series) is not None
        assert it.values_quarantined is False
        assert it.expected_value is None
    for it in scheduled_items:
        assert it.first_release_value is None
        assert it.revised_value is None
        assert it.previous_value is None
        assert it.expected_value is None

    # 2. Custom calendar validation: reject generic index pages & missing per-period URLs; accept archived per-period URLs!
    test_cal = tmp_path / 'cal_prov.json'
    test_cal.write_text(
        json.dumps({
            'schema_version': 1,
            'updated_at': '2026-12-27T00:00:00Z',
            'events': [
                {
                    'event_key': 'macro:cpi:generic-bad',
                    'series': 'CPI',
                    'title': 'CPI with Generic Index URL',
                    'source': 'BLS',
                    'source_url': 'https://www.bls.gov/cpi/',
                    'timezone': 'America/New_York',
                    'scheduled_at': '2026-12-10T08:30:00-05:00',
                    'status': 'published',
                    'first_release_value': '2.6',
                    'first_release_source_url': 'https://www.bls.gov/cpi/',
                    'previous_value': '2.5',
                    'unit': '%',
                },
                {
                    'event_key': 'macro:nfp:missing-rev-url',
                    'series': 'NFP',
                    'title': 'NFP Missing Per-Period URLs',
                    'source': 'BLS',
                    'source_url': 'https://www.bls.gov/schedule/news_release/empsit.htm',
                    'timezone': 'America/New_York',
                    'scheduled_at': '2026-12-04T08:30:00-05:00',
                    'status': 'revised',
                    'first_release_value': '19.5',
                    'revised_value': '20.2',
                    'revised_at': '2026-12-20T08:30:00-05:00',
                    'unit': '万人',
                },
                {
                    'event_key': 'macro:cpi:verified-per-period',
                    'series': 'CPI',
                    'title': 'CPI with Archived Per-Period Release URLs',
                    'source': 'BLS',
                    'source_url': 'https://www.bls.gov/schedule/news_release/cpi.htm',
                    'timezone': 'America/New_York',
                    'scheduled_at': '2026-12-10T08:30:00-05:00',
                    'status': 'revised',
                    'first_release_value': '2.6',
                    'first_release_source_url': 'https://www.bls.gov/news.release/archives/cpi_12102026.htm',
                    'revised_value': '2.7',
                    'revised_at': '2026-12-20T08:30:00-05:00',
                    'revised_source_url': 'https://www.bls.gov/news.release/archives/cpi_12202026.htm',
                    'previous_value': '2.5',
                    'unit': '%',
                },
            ],
        }),
        encoding='utf-8',
    )
    _, _, _, loaded = ns.load_macro_calendar(calendar_path=test_cal)
    by_k = {it.event_key: it for it in loaded}

    assert by_k['macro:cpi:generic-bad'].first_release_value is None
    assert by_k['macro:cpi:generic-bad'].previous_value is None
    assert by_k['macro:cpi:generic-bad'].values_quarantined is True
    assert by_k['macro:cpi:generic-bad'].warnings

    assert by_k['macro:nfp:missing-rev-url'].first_release_value is None
    assert by_k['macro:nfp:missing-rev-url'].revised_value is None
    assert by_k['macro:nfp:missing-rev-url'].revised_at is None
    assert by_k['macro:nfp:missing-rev-url'].values_quarantined is True

    ok_it = by_k['macro:cpi:verified-per-period']
    assert ok_it.first_release_value == '2.6'
    assert ok_it.revised_value == '2.7'
    assert ok_it.previous_value == '2.5'
    assert ok_it.values_quarantined is False


# ---------------------------------------------------------------------------
# ⑧ Coverage summary independent of list filters & scheduled never counts as published
# ---------------------------------------------------------------------------

def test_08_coverage_summary_independent_of_filters_and_scheduled_never_counts_as_published(owner):
    prefix = uuid4().hex[:6].upper()
    sym = f'C8{prefix}'
    t_now = datetime.now(timezone.utc)
    win_from = t_now - timedelta(days=30)
    win_to = t_now + timedelta(days=1)
    t_in_win = t_now - timedelta(days=5)

    with db.Session.begin() as s:
        prof_id, akey = _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=sym,
            market='US',
            currency='USD',
            asset_type='stock',
            display_name='Coverage Test Corp',
            tags=[f'tag-{prefix}'],
        )
        ne.record_profile_refresh_state(
            s,
            owner,
            prof_id,
            source='sec_edgar',
            status='ok_no_new',
            last_success_at=t_now,
            coverage_from=win_from,
            coverage_to=win_to,
        )

        # Ingest ONLY a scheduled event inside the window -> MUST NOT count as published!
        ni_sched, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'c8-sched-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/123456/sched.htm',
            title='Upcoming Earnings Schedule',
            summary='Scheduled only',
            published_at=t_in_win,
            evidence_locator={'kind': 'schedule'},
            entity_key=akey,
            entity_name='Coverage Test Corp',
        )
        ne.upsert_research_event(
            s,
            event_key=f'c8-sched-ev-{prefix}',
            subject_key=akey,
            subject_name='Coverage Test Corp',
            market='US',
            currency='USD',
            event_type='earnings',
            title='Scheduled Event Inside Window',
            scheduled_at=t_now + timedelta(days=7),
            status='scheduled',
            evidence_links=[(ni_sched.id, 'schedule_source', True)],
        )

        # Also ingest a published event from a DIFFERENT source (macro_cal_cpi) matching via tag
        ni_macro, _ = ne.ingest_public_news_evidence(
            s,
            source='macro_cal_cpi',
            external_id=f'c8-mac-{prefix}',
            canonical_url='https://www.bls.gov/news.release/archives/cpi_12102026.htm',
            title='Macro CPI',
            summary='Different source',
            published_at=t_in_win,
            evidence_locator={'series': 'CPI'},
            entity_key='macro:cpi',
            entity_name='CPI',
        )
        ne.upsert_research_event(
            s,
            event_key=f'c8-mac-ev-{prefix}',
            subject_key='macro:cpi',
            subject_name='CPI',
            market='US',
            currency='USD',
            event_type='macro_cpi',
            title='Macro CPI Published',
            occurred_at=t_in_win,
            tags=[f'tag-{prefix}'],
            evidence_links=[(ni_macro.id, 'primary', True)],
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    for params in (
        {'view': 'mainstream', 'profile_id': prof_id},
        {'view': 'scheduled', 'profile_id': prof_id},
        {'view': 'all', 'profile_id': prof_id},
        {'view': 'mainstream', 'profile_id': prof_id, 'matched_only': 'true'},
    ):
        resp = client.get('/api/news/events', params=params).json()
        assert resp['coverage_status'] == 'no_announcements_in_window', f'Failed for params={params}: {resp["coverage_status"]}'

    # Now ingest an actual published `sec_edgar` event inside the window -> covered across ALL views & filters!
    with db.Session.begin() as s:
        ni_pub, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'c8-pub-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/123456/pub.htm',
            title='Published 8-K',
            summary='Published',
            published_at=t_in_win,
            evidence_locator={'form': '8-K'},
            entity_key=akey,
            entity_name='Coverage Test Corp',
        )
        ne.upsert_research_event(
            s,
            event_key=f'c8-pub-ev-{prefix}',
            subject_key=akey,
            subject_name='Coverage Test Corp',
            market='US',
            currency='USD',
            event_type='sec_8_k',
            title='Published 8-K Event',
            occurred_at=t_in_win,
            evidence_links=[(ni_pub.id, 'primary', True)],
        )

    for params in (
        {'view': 'mainstream', 'profile_id': prof_id},
        {'view': 'scheduled', 'profile_id': prof_id},
        {'view': 'all', 'status': 'retracted', 'profile_id': prof_id},
        {'view': 'mainstream', 'matched_only': 'true', 'profile_id': prof_id},
    ):
        resp = client.get('/api/news/events', params=params).json()
        assert resp['coverage_status'] == 'covered', f'Coverage drifted with filter params={params}'


# ---------------------------------------------------------------------------
# ⑨ Event list SQL-level bounded pagination (no full-table ORM load, read-only, isolated)
# ---------------------------------------------------------------------------

def test_09_event_list_sql_pagination_bounded_no_full_load_and_readonly(owner, monkeypatch):
    owner_a = owner
    owner_b = str(uuid4())
    prefix = uuid4().hex[:6].upper()
    sym = f'P9{prefix}'
    base_dt = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)

    with db.Session.begin() as s:
        prof_id, akey = _seed_manual_holding_and_profile(
            s,
            owner_id=owner_a,
            symbol=sym,
            market='US',
            currency='USD',
            asset_type='stock',
            display_name='Pagination Test Co',
            tags=[f'p9tag-{prefix}'],
        )
        # Seed 80 background events + 3 owner-matched events (including tie-timestamp relevance order)
        for i in range(80):
            dt_i = base_dt + timedelta(minutes=i)
            ni = db.NewsItem(
                id=db.uid(),
                source='sec_edgar',
                external_id=f'p9-bg-{prefix}-{i}',
                content_version=1,
                canonical_url=f'https://www.sec.gov/Archives/edgar/data/888888/bg{i}.htm',
                title=f'BG {i}',
                summary='BG',
                published_at=dt_i,
                fetched_at=dt_i,
                evidence_locator={'i': i},
                parser_version='v1',
                content_sha256=f'p9{prefix}{i:056d}'[:64],
                entity_key=f'stock:US:USD:BG{prefix}{i}',
                entity_name=f'BG{i}',
                correction_status='original',
                quality_status='passed',
                quality_issues=[],
                is_official=True,
                payload={},
            )
            s.add(ni)
            s.flush()
            ev = db.ResearchEvent(
                id=db.uid(),
                event_key=f'p9-bg-ev-{prefix}-{i}',
                subject_key=f'stock:US:USD:BG{prefix}{i}',
                subject_name=f'BG{i}',
                market='US',
                currency='USD',
                event_type='filing',
                title=f'BG Event {i}',
                summary='BG',
                occurred_at=dt_i,
                status='published',
                quality_status='passed',
                quality_issues=[],
                revision_count=0,
                latest_evidence_id=ni.id,
                tags=[],
                payload={},
            )
            s.add(ev)
            s.flush()
            s.add(
                db.ResearchEventEvidence(
                    id=db.uid(),
                    event_id=ev.id,
                    news_item_id=ni.id,
                    relation_type='primary',
                    is_primary=True,
                )
            )

        # Two matched events at the EXACT same timestamp (direct rel=100 vs tag rel=50) + one newer
        tie_dt = base_dt + timedelta(days=5)
        new_dt = base_dt + timedelta(days=6)

        ni_high, _ = ne.ingest_public_news_evidence(
            s, source='sec_edgar', external_id=f'p9-hi-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/888888/hi.htm',
            title='Direct Tie High', summary='Direct', published_at=tie_dt,
            evidence_locator={'k': 'hi'}, entity_key=akey, entity_name='Pagination Test Co',
        )
        ev_high, _ = ne.upsert_research_event(
            s, event_key=f'p9-hi-ev-{prefix}', subject_key=akey, subject_name='Pagination Test Co',
            market='US', currency='USD', event_type='filing', title='Direct Tie High',
            occurred_at=tie_dt, evidence_links=[(ni_high.id, 'primary', True)],
        )

        ni_low, _ = ne.ingest_public_news_evidence(
            s, source='macro_calendar', external_id=f'p9-lo-{prefix}',
            canonical_url='https://www.federalreserve.gov/newsevents/lo.htm',
            title='Tag Tie Low', summary='Tag', published_at=tie_dt,
            evidence_locator={'k': 'lo'}, entity_key='macro:tie', entity_name='Macro Tie',
        )
        ev_low, _ = ne.upsert_research_event(
            s, event_key=f'p9-lo-ev-{prefix}', subject_key='macro:tie', subject_name='Macro Tie',
            market='US', currency='USD', event_type='macro_release', title='Tag Tie Low',
            occurred_at=tie_dt, tags=[f'p9tag-{prefix}'], evidence_links=[(ni_low.id, 'primary', True)],
        )

        ni_top, _ = ne.ingest_public_news_evidence(
            s, source='sec_edgar', external_id=f'p9-top-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/888888/top.htm',
            title='Newest Top', summary='Top', published_at=new_dt,
            evidence_locator={'k': 'top'}, entity_key=akey, entity_name='Pagination Test Co',
        )
        ev_top, _ = ne.upsert_research_event(
            s, event_key=f'p9-top-ev-{prefix}', subject_key=akey, subject_name='Pagination Test Co',
            market='US', currency='USD', event_type='filing', title='Newest Top',
            occurred_at=new_dt, evidence_links=[(ni_top.id, 'primary', True)],
        )
        expected_matched = [ev_top.id, ev_high.id, ev_low.id]

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    sql_log: list[str] = []

    def _on_sql(conn, cursor, stmt, params, ctx, many):
        sql_log.append(stmt.strip().upper())

    event.listen(db.engine, 'before_cursor_execute', _on_sql)
    try:
        r_page = client.get('/api/news/events', params={'view': 'mainstream', 'limit': 5})
    finally:
        event.remove(db.engine, 'before_cursor_execute', _on_sql)

    assert r_page.status_code == 200
    assert len(r_page.json()['items']) == 5
    # Strict read-only SQL
    assert sql_log and all(s.split()[0] in {'SELECT', 'SHOW', 'SET', 'BEGIN'} for s in sql_log)
    # Main `FROM research_events` query MUST be bounded with LIMIT (no unbounded full-table scan!)
    ev_queries = [s for s in sql_log if 'FROM RESEARCH_EVENTS' in s]
    assert ev_queries and all('LIMIT' in q for q in ev_queries)

    # Walk matched_only pages with limit=1 -> exact order [ev_top, ev_high, ev_low], zero dup/skip
    walked: list[str] = []
    cur: str | None = None
    for _ in range(5):
        params: dict[str, object] = {'view': 'mainstream', 'matched_only': 'true', 'profile_id': prof_id, 'limit': 1}
        if cur:
            params['cursor'] = cur
        pg = client.get('/api/news/events', params=params).json()
        walked.extend(it['id'] for it in pg['items'])
        if not pg['has_more']:
            break
        cur = pg['next_cursor']
    assert walked == expected_matched

    # Owner B isolation: matched_only returns 0 items
    monkeypatch.setenv('LOCAL_OWNER', owner_b)
    b_pg = client.get('/api/news/events', params={'view': 'mainstream', 'matched_only': 'true'}).json()
    assert b_pg['items'] == []


# ---------------------------------------------------------------------------
# ⑩ CN fund external_id stability (no row index `idx`, cross-page dedup)
# ---------------------------------------------------------------------------

def test_10_cn_fund_external_id_stable_no_row_index_and_cross_page_dedup(owner):
    code = f'{int(uuid4().hex[:5], 16) % 899999 + 100000:06d}'
    today_str = pcal.bj_today().isoformat()
    old_str = (pcal.bj_today() - timedelta(days=95)).isoformat()

    # 1. HTML table without upstream ID: shifting row index (0 -> 1) MUST produce identical external_id!
    html_v1 = f'''<table>
      <tr><td><a href="https://fundf10.eastmoney.com/ann_detail.html?b=2&amp;a=1">关于{code}暂停大额申购公告</a></td><td>{today_str}</td></tr>
      <tr><td>关于{code}年度分红公告</td><td>{today_str}</td></tr>
    </table>'''
    html_v2_shifted = f'''<table>
      <tr><td>关于{code}最新季报披露公告</td><td>{today_str}</td></tr>
      <tr><td><a href="https://fundf10.eastmoney.com/ann_detail.html?a=1&amp;b=2">关于{code}暂停大额申购公告</a></td><td>{today_str}</td></tr>
      <tr><td>关于{code}年度分红公告</td><td>{today_str}</td></tr>
    </table>'''

    r1 = ns.parse_fundf10_disclosures_safely(code, html_v1)
    r2 = ns.parse_fundf10_disclosures_safely(code, html_v2_shifted)
    map1 = {r['title']: r['external_id'] for r in r1}
    map2 = {r['title']: r['external_id'] for r in r2}

    assert map1[f'关于{code}暂停大额申购公告'] == map2[f'关于{code}暂停大额申购公告']
    assert ':url:' in map1[f'关于{code}暂停大额申购公告']
    assert map1[f'关于{code}年度分红公告'] == map2[f'关于{code}年度分红公告']
    assert ':h:' in map1[f'关于{code}年度分红公告']

    # 2. Cross-page overlap during pagination (same announcement appears on bottom of p1 and top of p2) -> deduped cleanly!
    shared_row = {
        'ID': f'SHARED_{code}',
        'TITLE': f'关于{code}限制大额申购公告',
        'PUBLISHDATE': today_str,
        'URL': f'https://fundf10.eastmoney.com/ann_shared_{code}.html',
    }
    boundary_row = {
        'ID': f'OLD_{code}',
        'TITLE': f'关于{code}季度报告',
        'PUBLISHDATE': old_str,
        'URL': f'https://fundf10.eastmoney.com/ann_old_{code}.html',
    }

    def _fetch_overlap(_c: str, page_idx: int) -> str:
        if page_idx == 1:
            # 20 rows ending with shared_row
            filler = [
                {'ID': f'F{i}', 'TITLE': f'普通净值提示{i}', 'PUBLISHDATE': today_str}
                for i in range(19)
            ]
            return json.dumps({'TotalCount': 22, 'Data': [*filler, shared_row]})
        # Page 2 starts with the SAME shared_row (page drift!) and ends with boundary_row
        return json.dumps({'TotalCount': 22, 'Data': [shared_row, boundary_row]})

    with db.Session.begin() as s:
        _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=code,
            market='FUND_CN',
            currency='CNY',
            asset_type='fund',
            display_name='Overlap Fund',
        )

    res1 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_overlap)
    assert res1.ok is True
    assert res1.pages_fetched == 2
    assert res1.ingested_items == 2  # shared_row counted ONCE + boundary_row!

    # Second run is 100% idempotent
    res2 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_overlap)
    assert res2.ok is True
    assert res2.ingested_items == 0
    assert res2.deduplicated_items == 2


def test_10b_cn_fund_replay_before_and_across_1600_bj_preserves_first_timestamp_and_real_revisions(
    owner, monkeypatch
):
    code = f'{int(uuid4().hex[:5], 16) % 899999 + 100000:06d}'
    ann_day = date(2026, 12, 28)
    ann_day_str = ann_day.isoformat()
    old_str = (ann_day - timedelta(days=95)).isoformat()

    t_morning_1 = datetime(2026, 12, 28, 10, 5, 0, tzinfo=ns.BJ_TZ).astimezone(timezone.utc)
    t_morning_2 = datetime(2026, 12, 28, 10, 15, 0, tzinfo=ns.BJ_TZ).astimezone(timezone.utc)
    t_after_16 = datetime(2026, 12, 28, 18, 30, 0, tzinfo=ns.BJ_TZ).astimezone(timezone.utc)
    t_revision = datetime(2026, 12, 28, 18, 45, 0, tzinfo=ns.BJ_TZ).astimezone(timezone.utc)
    cur_clock = {'now': t_morning_1}
    monkeypatch.setattr(ns, 'now', lambda: cur_clock['now'])

    with db.Session.begin() as s:
        _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=code,
            market='FUND_CN',
            currency='CNY',
            asset_type='fund',
            display_name='Clock Replay Fund',
        )

    title_state = {'title': f'关于{code}暂停大额申购公告'}

    def _fetch_single(_c: str, page_idx: int) -> str:
        return json.dumps({
            'TotalCount': 2,
            'Data': [
                {
                    'ID': f'CLK_{code}',
                    'TITLE': title_state['title'],
                    'PUBLISHDATE': ann_day_str,
                    'URL': f'https://fundf10.eastmoney.com/ann_clk_{code}.html',
                },
                {
                    'ID': f'CLK_OLD_{code}',
                    'TITLE': f'关于{code}季度报告',
                    'PUBLISHDATE': old_str,
                    'URL': f'https://fundf10.eastmoney.com/ann_clk_old_{code}.html',
                },
            ],
        })

    # 1. First run at 10:05 BJ (before 16:00 BJ) -> clamps today's published_at to 10:05 BJ
    r1 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_single)
    assert r1.ok is True and r1.ingested_items == 2 and r1.deduplicated_items == 0

    # 2. Replay at 10:15 BJ (still before 16:00 BJ) -> MUST reuse 10:05 BJ, 0 new items!
    cur_clock['now'] = t_morning_2
    r2 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_single)
    assert r2.ok is True and r2.ingested_items == 0 and r2.deduplicated_items == 2

    # 3. Replay at 18:30 BJ (crossing 16:00 BJ!) -> MUST still reuse 10:05 BJ, 0 new items!
    cur_clock['now'] = t_after_16
    r3 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_single)
    assert r3.ok is True and r3.ingested_items == 0 and r3.deduplicated_items == 2

    # 3b. Legacy row compatibility (evidence_locator without 'date') -> still reuses 10:05 BJ!
    with db.Session.begin() as s:
        legacy_row = (
            s.query(db.NewsItem)
            .filter(
                db.NewsItem.source == 'fundf10_cn',
                db.NewsItem.external_id.contains(f'CLK_{code}'),
            )
            .first()
        )
        assert legacy_row is not None
        legacy_row.evidence_locator = {'fund_code': code, 'category': 'purchase_limit'}
    r3b = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_single)
    assert r3b.ok is True and r3b.ingested_items == 0 and r3b.deduplicated_items == 2

    # 4. Genuine title revision at 18:45 BJ -> MUST still create a real revision!
    cur_clock['now'] = t_revision
    title_state['title'] = f'关于{code}暂停大额申购公告（更正版）'
    r4 = ns.refresh_cn_fund_disclosures(owner, code, fetch_raw_fn=_fetch_single)
    assert r4.ok is True and r4.ingested_items == 1 and r4.deduplicated_items == 1


# ---------------------------------------------------------------------------
# ⑪ Regression: Same-published_at 253 EUR events pagination (no 200 cap, exact live relevance order)
# ---------------------------------------------------------------------------

def test_11_event_list_same_timestamp_253_events_full_pagination_and_live_relevance(owner):
    prefix = uuid4().hex[:6].upper()
    sym_direct = f'E253D{prefix[:3]}'
    tag_name = f'eur-tie-{prefix}'
    same_ts = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

    created_ids: list[str] = []
    direct_ids: set[str] = set()
    tag_ids: set[str] = set()

    with db.Session.begin() as s:
        _pid, direct_key = _seed_manual_holding_and_profile(
            s,
            owner_id=owner,
            symbol=sym_direct,
            market='US',
            currency='EUR',
            asset_type='stock',
            display_name='EUR Tie Direct Co',
            tags=[tag_name],
        )

        # Insert 253 passed EUR events with the EXACT SAME effective published_at:
        # - 3 direct-matched (live_rel=100), 4 tag-matched (live_rel=50), 246 unmatched (live_rel=0)
        # Note: deliberately skip ProfileEventMatch rows to also prove live relevance ordering works!
        for i in range(253):
            if i in {10, 120, 240}:
                subj = direct_key
                ev_tags: list[str] = []
            elif i in {20, 90, 180, 250}:
                subj = f'stock:US:EUR:TAG{prefix}{i:03d}'
                ev_tags = [tag_name]
            else:
                subj = f'stock:US:EUR:EUR{prefix}{i:03d}'
                ev_tags = []

            ni = db.NewsItem(
                id=db.uid(),
                source='sec_edgar',
                external_id=f'eur253-{prefix}-{i:03d}',
                content_version=1,
                canonical_url=f'https://www.sec.gov/Archives/edgar/data/777777/e{i:03d}.htm',
                title=f'EUR Tie Event {i:03d}',
                summary='Same timestamp test',
                published_at=same_ts,
                fetched_at=same_ts,
                evidence_locator={'i': i},
                parser_version='v1',
                content_sha256=f'e253{prefix}{i:054d}'[:64],
                entity_key=subj,
                entity_name=f'EUR Entity {i:03d}',
                correction_status='original',
                quality_status='passed',
                quality_issues=[],
                is_official=True,
                payload={},
            )
            s.add(ni)
            s.flush()
            ev = db.ResearchEvent(
                id=db.uid(),
                event_key=f'eur253-ev-{prefix}-{i:03d}',
                subject_key=subj,
                subject_name=f'EUR Entity {i:03d}',
                market='US',
                currency='EUR',
                event_type='filing',
                title=f'EUR Tie Event {i:03d}',
                summary='Same timestamp test',
                occurred_at=same_ts,
                status='published',
                quality_status='passed',
                quality_issues=[],
                revision_count=0,
                latest_evidence_id=ni.id,
                tags=ev_tags,
                payload={},
            )
            s.add(ev)
            s.flush()
            s.add(
                db.ResearchEventEvidence(
                    id=db.uid(),
                    event_id=ev.id,
                    news_item_id=ni.id,
                    relation_type='primary',
                    is_primary=True,
                )
            )
            created_ids.append(ev.id)
            if i in {10, 120, 240}:
                direct_ids.add(ev.id)
            elif i in {20, 90, 180, 250}:
                tag_ids.add(ev.id)

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    walked_ids: list[str] = []
    cur: str | None = None
    pages = 0
    while True:
        params: dict[str, object] = {'view': 'mainstream', 'currency': 'EUR', 'limit': 50}
        if cur:
            params['cursor'] = cur
        resp = client.get('/api/news/events', params=params)
        assert resp.status_code == 200, resp.text
        pg = resp.json()
        pages += 1
        walked_ids.extend(it['id'] for it in pg['items'])
        if not pg['has_more']:
            break
        cur = pg['next_cursor']
        assert cur
        assert pages <= 50

    # Must retrieve ALL 253 events (6 pages of 50+50+50+50+50+3), ZERO duplicates, ZERO skips!
    got_ours = [eid for eid in walked_ids if eid in set(created_ids)]
    assert len(got_ours) == 253
    assert len(set(got_ours)) == 253
    # First 3 MUST be direct-matched (rel=100, id DESC), next 4 MUST be tag-matched (rel=50, id DESC), rest unmatched (id DESC)!
    assert got_ours[:3] == sorted(direct_ids, reverse=True)
    assert got_ours[3:7] == sorted(tag_ids, reverse=True)
    unmatched_ids = set(created_ids) - direct_ids - tag_ids
    assert got_ours[7:] == sorted(unmatched_ids, reverse=True)


# ---------------------------------------------------------------------------
# ⑫ Regression: CN fund total=101 edge cases (premature empty page, 2099 date, duplicate shortfall)
# ---------------------------------------------------------------------------

def test_12_cn_fund_total_101_premature_empty_anomalous_date_and_duplicate_gap_block_watermark(owner):
    today_bj = pcal.bj_today()
    t_old = datetime.now(timezone.utc) - timedelta(days=2)
    t_old_from = t_old - timedelta(days=90)

    def _seed_fund_with_old_watermark() -> tuple[str, str]:
        fcode = f'{int(uuid4().hex[:5], 16) % 899999 + 100000:06d}'
        with db.Session.begin() as s:
            pid, _akey = _seed_manual_holding_and_profile(
                s,
                owner_id=owner,
                symbol=fcode,
                market='FUND_CN',
                currency='CNY',
                asset_type='fund',
                display_name=f'Edge Fund {fcode}',
            )
            ne.record_profile_refresh_state(
                s,
                owner,
                pid,
                source='fundf10_cn',
                status='ok_no_new',
                last_success_at=t_old,
                coverage_from=t_old_from,
                coverage_to=t_old,
                watermark_payload={'coverage_complete': True},
            )
        return fcode, pid

    def _assert_watermark_preserved(pid: str) -> None:
        with db.Session() as s:
            st = s.scalar(
                select(db.ProfileRefreshState).where(
                    db.ProfileRefreshState.owner_id == owner,
                    db.ProfileRefreshState.profile_id == pid,
                    db.ProfileRefreshState.source == 'fundf10_cn',
                )
            )
            assert st is not None
            assert st.status == 'failed'
            assert abs((st.last_success_at - t_old).total_seconds()) < 2
            assert abs((st.coverage_to - t_old).total_seconds()) < 2

    def _recent_row(fcode: str, idx: int, *, pub_date: str | None = None, allowlisted: bool = False) -> dict:
        d_str = pub_date or (today_bj - timedelta(days=(idx % 40) + 1)).isoformat()
        title = f'关于基金{fcode}分红公告#{idx}' if allowlisted else f'基金{fcode}普通净值提示#{idx}'
        return {
            'ID': f'R{fcode}_{idx:03d}',
            'TITLE': title,
            'PUBLISHDATE': d_str,
            'URL': f'https://fundf10.eastmoney.com/ann_{fcode}_{idx:03d}.html',
        }

    # Case 12A: total=101, Page 1 has 20 rows (all recent), Page 2 returns premature empty [] -> NOT complete!
    code_a, pid_a = _seed_fund_with_old_watermark()

    def _fetch_premature_empty(_c: str, page_idx: int) -> str:
        if page_idx == 1:
            rows = [_recent_row(code_a, i, allowlisted=(i == 0)) for i in range(20)]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        return json.dumps({'TotalCount': 101, 'Data': []})

    res_a = ns.refresh_cn_fund_disclosures(owner, code_a, fetch_raw_fn=_fetch_premature_empty)
    assert res_a.ok is False
    assert res_a.coverage_complete is False
    assert res_a.partial_coverage is True
    assert res_a.watermark_advanced is False
    assert res_a.ingested_items == 1  # Valid announcement from page 1 preserved!
    assert any('空页' in w or '总计 101' in w for w in res_a.warnings)
    _assert_watermark_preserved(pid_a)

    # Case 12B: total=101 across 6 pages (20*5 + 1), with 1 row having anomalous 2099 date -> NOT complete!
    code_b, pid_b = _seed_fund_with_old_watermark()

    def _fetch_with_2099(_c: str, page_idx: int) -> str:
        if 1 <= page_idx <= 5:
            start = (page_idx - 1) * 20
            rows = [
                _recent_row(
                    code_b,
                    i,
                    pub_date='2099-05-01' if i == 50 else None,
                    allowlisted=(i in {0, 50}),
                )
                for i in range(start, start + 20)
            ]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        if page_idx == 6:
            return json.dumps({'TotalCount': 101, 'Data': [_recent_row(code_b, 100, allowlisted=True)]})
        return json.dumps({'TotalCount': 101, 'Data': []})

    res_b = ns.refresh_cn_fund_disclosures(owner, code_b, fetch_raw_fn=_fetch_with_2099)
    assert res_b.ok is False
    assert res_b.coverage_complete is False
    assert res_b.partial_coverage is True
    assert res_b.watermark_advanced is False
    assert res_b.anomalous_date_count == 1
    assert res_b.ingested_items == 2  # Valid items (0 and 100) preserved; 2099 item (50) skipped!
    assert any('日期格式异常' in w or '未来日期' in w for w in res_b.warnings)
    _assert_watermark_preserved(pid_b)

    # Case 12C: total=101 across 6 pages (all recent, <90d), 1 cross-page duplicate causes 100 unique (1 missed!) -> NOT complete!
    code_c, pid_c = _seed_fund_with_old_watermark()

    def _fetch_dup_shortfall(_c: str, page_idx: int) -> str:
        if page_idx == 1:
            rows = [_recent_row(code_c, i, allowlisted=(i == 0)) for i in range(20)]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        if page_idx == 2:
            # First row duplicates item 19 from page 1, pushing one unique item out of the 101-row result!
            rows = [_recent_row(code_c, 19)] + [_recent_row(code_c, i) for i in range(20, 39)]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        if 3 <= page_idx <= 5:
            start = (page_idx - 1) * 20 - 1
            rows = [_recent_row(code_c, i) for i in range(start, start + 20)]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        if page_idx == 6:
            # 101st raw row is index 99 -> only 100 unique rows (0..99), missing 101st item!
            return json.dumps({'TotalCount': 101, 'Data': [_recent_row(code_c, 99, allowlisted=True)]})
        return json.dumps({'TotalCount': 101, 'Data': []})

    res_c = ns.refresh_cn_fund_disclosures(owner, code_c, fetch_raw_fn=_fetch_dup_shortfall)
    assert res_c.ok is False
    assert res_c.coverage_complete is False
    assert res_c.partial_coverage is True
    assert res_c.watermark_advanced is False
    assert res_c.ingested_items == 2  # Valid announcements (0 and 99) still preserved!
    assert any('跨页重复' in w or '缺口' in w for w in res_c.warnings)
    _assert_watermark_preserved(pid_c)

    # Case 12D (Positive control): clean 101 unique valid rows across 6 pages -> complete & advances watermark!
    code_d, pid_d = _seed_fund_with_old_watermark()

    def _fetch_clean_101(_c: str, page_idx: int) -> str:
        if 1 <= page_idx <= 5:
            start = (page_idx - 1) * 20
            rows = [_recent_row(code_d, i, allowlisted=(i == 0)) for i in range(start, start + 20)]
            return json.dumps({'TotalCount': 101, 'Data': rows})
        if page_idx == 6:
            return json.dumps({'TotalCount': 101, 'Data': [_recent_row(code_d, 100, allowlisted=True)]})
        return json.dumps({'TotalCount': 101, 'Data': []})

    res_d = ns.refresh_cn_fund_disclosures(owner, code_d, fetch_raw_fn=_fetch_clean_101)
    assert res_d.ok is True
    assert res_d.pages_fetched == 6
    assert res_d.coverage_complete is True
    assert res_d.partial_coverage is False
    assert res_d.watermark_advanced is True
    assert res_d.ingested_items == 2
    with db.Session() as s:
        st_d = s.scalar(
            select(db.ProfileRefreshState).where(
                db.ProfileRefreshState.owner_id == owner,
                db.ProfileRefreshState.profile_id == pid_d,
                db.ProfileRefreshState.source == 'fundf10_cn',
            )
        )
        assert st_d is not None and st_d.status == 'ok_with_events' and st_d.last_success_at > t_old

