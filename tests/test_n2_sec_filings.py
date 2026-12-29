"""N2 SEC EDGAR entity binding, offline filing refresh, watermark preservation, sanitizer & zero-network read tests."""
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
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))

from app import db, main, news_events, outbound_http, research_jobs, research_profiles, sec_client
from app.db import NewsItem, ProfileEventMatch, ProfileRefreshState, ResearchEvent, ResearchJob, Session
from app.outbound_http import OutboundHttpError
from test_news_desk import batch, holding


@pytest.fixture
def client(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return TestClient(main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000))


class _Chunks(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes):
        self.chunks = chunks
        self.closed = False

    def __iter__(self):
        yield from self.chunks

    def close(self):
        self.closed = True


def _seed_us_holding(client, symbol: str = 'AAPL', name: str = 'Apple Inc.', asset_type: str = 'stock') -> tuple[str, dict]:
    """Create a confirmed US manual holding and return (asset_key, created_profile)."""
    resp = batch(
        client,
        holding(currency='USD', symbol=symbol, value='2000', asset_type=asset_type, market='US'),
    )
    assert resp.status_code == 200, resp.text
    hv = client.get('/api/dashboard/all').json()['holding_view']
    asset = next(a for a in hv['assets'] if a['symbol'] == symbol)
    asset_key = asset['key']

    up = client.post(
        '/api/instruments/profiles',
        json={
            'rows': [
                {
                    'client_row_id': f'p-{symbol}',
                    'asset_key': asset_key,
                    'display_name': name,
                    'asset_type': asset_type,
                    'market': 'US',
                    'currency': 'USD',
                    'raw_symbol': symbol,
                    'canonical_code': symbol,
                    'provider_symbol': symbol,
                    'source': 'manual',
                    'manual_name': True,
                }
            ]
        },
    )
    assert up.status_code == 200, up.text
    prof = up.json()['results'][0]['profile']
    return asset_key, prof


def _make_sec_submissions(
    *,
    cik: str = '0000320193',
    name: str = 'Apple Inc.',
    tickers: list[str] | None = None,
    exchanges: list[str] | None = None,
    filings: list[dict],
) -> dict:
    cols: dict[str, list] = {
        'accessionNumber': [],
        'filingDate': [],
        'acceptanceDateTime': [],
        'reportDate': [],
        'form': [],
        'primaryDocument': [],
        'primaryDocDescription': [],
        'items': [],
        'fileNumber': [],
        'filmNumber': [],
        'amendsAccessionNumber': [],
        'retractedAccessionNumber': [],
        'targetForm': [],
    }
    for f in filings:
        for k in cols:
            cols[k].append(f.get(k, [] if k == 'items' else ''))
    return {
        'cik': cik,
        'entityType': 'operating',
        'sic': '3571',
        'sicDescription': 'ELECTRONIC COMPUTERS',
        'name': name,
        'tickers': tickers if tickers is not None else ['AAPL'],
        'exchanges': exchanges if exchanges is not None else ['Nasdaq'],
        'category': 'Large accelerated filer',
        'filings': {'recent': cols},
    }


def test_n2_cik_normalization_outbound_isolation_and_shared_budget(tmp_path, monkeypatch):
    # 1. CIK normalization
    assert sec_client.normalize_cik('320193') == '0000320193'
    assert sec_client.normalize_cik('CIK0000320193') == '0000320193'
    assert sec_client.normalize_cik('cik 789019') == '0000789019'
    for bad in ['', '0', '0000000000', 'AAPL', '12345678901', '320193;drop']:
        with pytest.raises(ValueError):
            sec_client.normalize_cik(bad)

    # 2. Outbound `'sec'` domain isolation: only data.sec.gov & www.sec.gov, no redirects, no cookies, no trust_env
    sec_http = outbound_http.get_domain_client('sec')
    assert not sec_http.follow_redirects
    assert not sec_http.trust_env
    assert sec_http is not outbound_http.get_domain_client('fx')
    assert sec_http is not outbound_http.get_domain_client('market')

    for bad_url in [
        'https://example.org/submissions/CIK0000320193.json',
        'http://data.sec.gov/submissions/CIK0000320193.json',
        'https://user:pass@data.sec.gov/submissions/CIK0000320193.json',
        'https://data.sec.gov:8443/submissions/CIK0000320193.json',
    ]:
        with pytest.raises(ValueError):
            outbound_http.validate_domain_url('sec', bad_url)

    # 3. Shared cross-instance 2 req/s project budget (0.5s spacing)
    now_box = [1000.0]
    sleeps: list[float] = []

    def fake_time() -> float:
        return now_box[0]

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        now_box[0] += secs

    sec_client.reset_sec_rate_budget(budget_dir=tmp_path)
    w1 = sec_client.acquire_sec_rate_slot(
        min_interval_sec=0.5,
        budget_dir=tmp_path,
        time_fn=fake_time,
        sleep_fn=fake_sleep,
    )
    assert w1 == 0.0
    # Simulate a second process (clearing only in-process cache while keeping shared state file)
    sec_client._IN_PROCESS_LAST_TS.clear()
    now_box[0] += 0.1
    w2 = sec_client.acquire_sec_rate_slot(
        min_interval_sec=0.5,
        budget_dir=tmp_path,
        time_fn=fake_time,
        sleep_fn=fake_sleep,
    )
    assert abs(w2 - 0.4) < 1e-6
    assert len(sleeps) == 1 and abs(sleeps[0] - 0.4) < 1e-6

    # 4. Verify real transport request headers & redirect blocking
    captured: list[httpx.Request] = []

    def fake_handle(self, request: httpx.Request):
        captured.append(request)
        return httpx.Response(302, headers={'Location': 'https://evil.example/redirect'}, stream=_Chunks(b'moved'))

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', fake_handle)
    outbound_http.reset_outbound_state('sec')
    with pytest.raises(OutboundHttpError) as exc_info:
        sec_client.fetch_sec_submissions_raw(
            '320193',
            budget_dir=tmp_path,
            min_interval_sec=0.0,
            max_retries=0,
        )
    assert exc_info.value.kind == 'redirect_blocked'
    assert len(captured) == 1
    assert captured[0].url.host == 'data.sec.gov'
    assert captured[0].url.path == '/submissions/CIK0000320193.json'
    assert 'PortfolioObservatory' in captured[0].headers.get('user-agent', '')


def test_n2_sec_binding_preview_confirm_and_exposure_enum_separation(client, monkeypatch):
    # No model keys required at any point
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)

    _asset_key, prof = _seed_us_holding(client, 'AAPL', 'Apple Inc.', 'stock')
    pid = prof['id']

    # 1. Standard exposure enums strictly separated from free research tags
    cat = client.get('/api/news/standard-exposures')
    assert cat.status_code == 200
    codes = {item['code'] for item in cat.json()['items']}
    assert {'us_rates', 'us_tech_ai', 'us_equity_broad'} <= codes

    bad_exp = client.put(
        f'/api/news/profiles/{pid}/preferences',
        json={
            'version': prof['version'],
            'tags': ['核心持仓'],
            'bookmarks': [],
            'standard_exposures': ['随便写的自由文本'],
        },
    )
    assert bad_exp.status_code == 422

    ok_pref = client.put(
        f'/api/news/profiles/{pid}/preferences',
        json={
            'version': prof['version'],
            'tags': ['核心持仓', '财报跟踪'],
            'bookmarks': [],
            'standard_exposures': ['us_tech_ai', 'us_equity_broad'],
        },
    )
    assert ok_pref.status_code == 200, ok_pref.text
    prof = ok_pref.json()['profile']
    assert prof['tags'] == ['核心持仓', '财报跟踪']
    assert prof['standard_exposures'] == ['us_tech_ai', 'us_equity_broad']
    assert all(not k.startswith('_') for k in prof['field_sources'].keys())

    # 2. Cannot trigger SEC refresh before CIK preview + manual confirm (no ticker guessing!)
    unconfirmed_ref = client.post(f'/api/news/profiles/{pid}/sec-refresh', json={})
    assert unconfirmed_ref.status_code == 422

    # Direct PATCH of external_ids.cik normalizes to 10 digits but still does NOT mark confirmed
    patched = client.patch(
        f'/api/instruments/profiles/{pid}',
        json={'version': prof['version'], 'external_ids': {'cik': '320193'}},
    )
    assert patched.status_code == 200
    prof = patched.json()['profile']
    assert prof['external_ids']['cik'] == '0000320193'
    assert prof['sec_binding']['confirmed'] is False
    assert client.post(f'/api/news/profiles/{pid}/sec-refresh', json={}).status_code == 422

    # 3. Offline manual preview (allow_network=False, zero network requests!)
    def forbid_network(*args, **kwargs):
        raise AssertionError('Offline preview must not make network calls')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_network)
    prev_off = client.post(
        f'/api/news/profiles/{pid}/sec-binding/preview',
        json={
            'version': prof['version'],
            'cik': '320193',
            'entity_kind': 'issuer',
            'manual_entity_name': 'Apple Inc.',
            'allow_network': False,
        },
    )
    assert prev_off.status_code == 200, prev_off.text
    p_data = prev_off.json()
    assert p_data['cik'] == '0000320193'
    assert p_data['used_network'] is False
    assert p_data['can_confirm'] is True
    assert p_data['manual_search_url'] == 'https://www.sec.gov/edgar/search/'

    # Reject wrong preview token
    bad_tok = client.post(
        f'/api/news/profiles/{pid}/sec-binding/confirm',
        json={
            'version': prof['version'],
            'cik': '0000320193',
            'entity_kind': 'issuer',
            'entity_name': 'Apple Inc.',
            'preview_token': 'wrong-token-1234',
            'source': 'manual_cik',
        },
    )
    assert bad_tok.status_code == 409

    # Confirm with valid preview token
    conf = client.post(
        f'/api/news/profiles/{pid}/sec-binding/confirm',
        json={
            'version': p_data['version'],
            'cik': p_data['cik'],
            'entity_kind': p_data['entity_kind'],
            'entity_name': p_data['entity_name'],
            'preview_token': p_data['preview_token'],
            'source': p_data['source'],
        },
    )
    assert conf.status_code == 200, conf.text
    prof = conf.json()['profile']
    assert prof['sec_binding']['confirmed'] is True
    assert prof['sec_binding']['cik'] == '0000320193'
    assert prof['sec_binding']['entity_kind'] == 'issuer'

    # 4. ETF entity kind warning when online preview detects mismatch
    _etf_key, etf_prof = _seed_us_holding(client, 'SPY', 'SPDR S&P 500 ETF', 'etf')
    monkeypatch.setattr(
        sec_client,
        'fetch_sec_entity_metadata',
        lambda cik: {
            'cik': cik,
            'entity_name': 'SPDR S&P 500 ETF TRUST',
            'entity_type': 'trust',
            'inferred_entity_kind': 'etf',
            'tickers': ['SPY'],
            'exchanges': ['NYSE Arca'],
            'sic_description': 'INVESTMENT TRUST',
            'recent_forms': ['N-CSR', '8-K'],
        },
    )
    etf_prev = client.post(
        f'/api/news/profiles/{etf_prof["id"]}/sec-binding/preview',
        json={
            'version': etf_prof['version'],
            'cik': '884394',
            'entity_kind': 'issuer',
            'allow_network': True,
        },
    )
    assert etf_prev.status_code == 200
    assert etf_prev.json()['cik'] == '0000884394'
    assert any('ETF' in w for w in etf_prev.json()['warnings'])


def test_n2_full_sec_refresh_lifecycle_dedup_amendment_retraction_429_and_body_sanitization(client, monkeypatch):
    """Cover: first fetch, repeat refresh with overlap dedup, amendment, retraction, same-name isolation,
    HTTP 429 watermark preservation, malformed/XSS body sanitization, and zero-network reads."""
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)

    # Disable auto-background wake race; execute research_jobs deterministically via run_research_job_once
    monkeypatch.setattr(research_jobs, 'signal_research_job_ready', lambda: None)

    # Seed 3 profiles:
    # - Alpha (confirmed CIK 0000320193)
    # - Same-name Beta (same display_name 'Acme Holdings', DIFFERENT confirmed CIK 0000999888)
    # - Unconfirmed Gamma (no confirmed CIK, same symbol/name trap)
    _, prof_a = _seed_us_holding(client, 'ACME', 'Acme Holdings', 'stock')
    _, prof_b = _seed_us_holding(client, 'ACMB', 'Acme Holdings', 'stock')
    _, prof_c = _seed_us_holding(client, 'ACMC', 'Acme Holdings', 'stock')

    def confirm_cik_offline(prof: dict, cik: str, entity_name: str) -> dict:
        pr = client.post(
            f'/api/news/profiles/{prof["id"]}/sec-binding/preview',
            json={
                'version': prof['version'],
                'cik': cik,
                'entity_kind': 'issuer',
                'manual_entity_name': entity_name,
                'allow_network': False,
            },
        ).json()
        cf = client.post(
            f'/api/news/profiles/{prof["id"]}/sec-binding/confirm',
            json={
                'version': pr['version'],
                'cik': pr['cik'],
                'entity_kind': pr['entity_kind'],
                'entity_name': pr['entity_name'],
                'preview_token': pr['preview_token'],
                'source': pr['source'],
            },
        )
        assert cf.status_code == 200
        return cf.json()['profile']

    prof_a = confirm_cik_offline(prof_a, '0000320193', 'Acme Holdings (Alpha)')
    prof_b = confirm_cik_offline(prof_b, '0000999888', 'Acme Holdings (Beta)')

    fixed_t1 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    # Inject a unified deterministic clock for both job enqueueing and job execution across all stages
    current_clock = [fixed_t1]
    orig_enqueue_sec = research_jobs.enqueue_sec_filings_refresh_job
    orig_run_once = research_jobs.run_research_job_once

    def _enqueue_sec_with_fixed_clock(*args, **kwargs):
        kwargs.setdefault('clock', lambda: current_clock[0])
        return orig_enqueue_sec(*args, **kwargs)

    def _run_once_with_fixed_clock(*args, **kwargs):
        kwargs.setdefault('clock', lambda: current_clock[0])
        return orig_run_once(*args, **kwargs)

    monkeypatch.setattr(research_jobs, 'enqueue_sec_filings_refresh_job', _enqueue_sec_with_fixed_clock)
    monkeypatch.setattr(research_jobs, 'run_research_job_once', _run_once_with_fixed_clock)

    sample_v1 = _make_sec_submissions(
        cik='0000320193',
        name='Acme Holdings (Alpha)',
        tickers=['ACME'],
        filings=[
            {
                'accessionNumber': '0000320193-26-000101',
                'filingDate': '2026-11-01',
                'acceptanceDateTime': '2026-11-01T20:15:00.000Z',
                'reportDate': '2026-09-30',
                'form': '10-K',
                'primaryDocument': 'acme-20260930.htm',
                'primaryDocDescription': '10-K Annual Report',
                'fileNumber': '001-36743',
            },
            {
                'accessionNumber': '0000320193-26-000102',
                'filingDate': '2026-11-15',
                'acceptanceDateTime': '2026-11-15T21:00:00.000Z',
                'reportDate': '2026-11-14',
                'form': '8-K',
                'primaryDocument': 'acme-8k.htm',
                'items': ['2.02', '9.01'],
            },
            {
                # Unsupported form (Form 4 insider trade) should be ignored
                'accessionNumber': '0000320193-26-000199',
                'filingDate': '2026-11-20',
                'acceptanceDateTime': '2026-11-20T18:00:00.000Z',
                'form': '4',
                'primaryDocument': 'form4.xml',
            },
            {
                # Older than 90-day initial window -> excluded
                'accessionNumber': '0000320193-26-000001',
                'filingDate': '2026-01-15',
                'acceptanceDateTime': '2026-01-15T18:00:00.000Z',
                'reportDate': '2025-12-31',
                'form': '10-K',
                'primaryDocument': 'old-10k.htm',
            },
        ],
    )

    # 1. First explicit SEC refresh for Profile A
    current_clock[0] = fixed_t1
    r1 = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-refresh',
        json={'lookback_days': 90, 'overlap_days': 7, 'force': True},
    )
    assert r1.status_code == 202, r1.text
    job1_id = r1.json()['id']

    ran = research_jobs.run_research_job_once(
        job_id_filter=job1_id,
        fetch_sec_fn=lambda cik: sample_v1,
    )
    assert ran is True

    j1 = client.get(f'/api/research/jobs/{job1_id}').json()
    assert j1['status'] == 'succeeded'
    assert j1['result_summary']['ingested_items'] == 2
    assert j1['result_summary']['created_events'] == 2
    assert j1['result_summary']['window_from'] == '2026-09-29'
    assert j1['result_summary']['window_to'] == '2026-12-28'

    # Verify same-name different-entity isolation:
    # Profile A matches both events; Profile B (different CIK) and Profile C (unconfirmed) match ZERO!
    ev_a = client.get(f'/api/news/events?profile_id={prof_a["id"]}').json()
    assert len(ev_a['items']) == 2
    assert ev_a['coverage_status'] == 'covered'
    assert all('未解析正文，不推断业绩' in item['summary'] for item in ev_a['items'])

    ev_b = client.get(f'/api/news/events?profile_id={prof_b["id"]}').json()
    assert ev_b['items'] == []
    ev_c = client.get(f'/api/news/events?profile_id={prof_c["id"]}').json()
    assert ev_c['items'] == []

    # 2. Repeat refresh (overlap rescan): same filings deduplicate cleanly, zero new items!
    fixed_t2 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    current_clock[0] = fixed_t2
    r2 = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-refresh',
        json={'lookback_days': 90, 'overlap_days': 7, 'force': True},
    )
    assert r2.status_code == 202
    job2_id = r2.json()['id']
    assert research_jobs.run_research_job_once(
        job_id_filter=job2_id,
        fetch_sec_fn=lambda cik: sample_v1,
    )
    j2 = client.get(f'/api/research/jobs/{job2_id}').json()
    assert j2['status'] == 'succeeded'
    assert j2['result_summary']['ingested_items'] == 0
    # Overlap window [2026-12-21..2026-12-30] has 0 filings in sample_v1; verify overlap window used!
    assert j2['result_summary']['window_from'] == '2026-12-21'
    assert j2['result_summary']['window_to'] == '2026-12-30'

    # 3. Amendment (10-K/A) & Retraction (RW withdrawing the 8-K) arriving in window
    fixed_t3 = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
    current_clock[0] = fixed_t3
    sample_v2 = _make_sec_submissions(
        cik='0000320193',
        name='Acme Holdings (Alpha)',
        tickers=['ACME'],
        filings=[
            {
                'accessionNumber': '0000320193-26-000101',
                'filingDate': '2026-11-01',
                'acceptanceDateTime': '2026-11-01T20:15:00.000Z',
                'reportDate': '2026-09-30',
                'form': '10-K',
                'primaryDocument': 'acme-20260930.htm',
            },
            {
                'accessionNumber': '0000320193-26-000155',
                'filingDate': '2026-12-26',
                'acceptanceDateTime': '2026-12-26T16:30:00.000Z',
                'reportDate': '2026-09-30',
                'form': '10-K/A',
                'primaryDocument': 'acme-20260930-a.htm',
                'primaryDocDescription': '10-K/A Amendment No. 1',
            },
            {
                'accessionNumber': '0000320193-26-000160',
                'filingDate': '2026-12-27',
                'acceptanceDateTime': '2026-12-27T06:00:00.000Z',
                'form': 'RW',
                'primaryDocument': 'acme-rw.htm',
                'retractedAccessionNumber': '0000320193-26-000102',
                'targetForm': '8-K',
            },
        ],
    )
    r3 = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-refresh',
        json={'lookback_days': 90, 'overlap_days': 7, 'force': True},
    )
    assert r3.status_code == 202
    job3_id = r3.json()['id']
    assert research_jobs.run_research_job_once(
        job_id_filter=job3_id,
        fetch_sec_fn=lambda cik: sample_v2,
    )
    j3 = client.get(f'/api/research/jobs/{job3_id}').json()
    assert j3['status'] == 'succeeded'
    assert j3['result_summary']['amendments_count'] == 1
    assert j3['result_summary']['retractions_count'] == 1
    assert j3['result_summary']['created_events'] == 0  # Attached to existing 10-K and 8-K events!

    ev_after = client.get(f'/api/news/events?profile_id={prof_a["id"]}').json()
    assert len(ev_after['items']) == 2
    by_type = {it['event_type']: it for it in ev_after['items']}
    assert by_type['sec_10_k']['status'] == 'revised'
    assert by_type['sec_10_k']['revision_count'] == 1
    assert by_type['sec_10_k']['evidence_count'] == 2
    assert by_type['sec_8_k']['status'] == 'retracted'
    assert by_type['sec_8_k']['evidence_count'] == 2

    # Check 10-K detail: both original 10-K and 10-K/A preserved with supersedes link
    ev_10k_id = by_type['sec_10_k']['id']
    det_10k = client.get(f'/api/news/events/{ev_10k_id}').json()
    assert len(det_10k['evidences']) == 2
    by_ext = {e['external_id']: e for e in det_10k['evidences']}
    assert by_ext['0000320193-26-000101']['correction_status'] == 'original'
    assert by_ext['0000320193-26-000155']['correction_status'] == 'amended'
    assert by_ext['0000320193-26-000155']['supersedes_item_id'] == by_ext['0000320193-26-000101']['id']
    assert by_ext['0000320193-26-000101']['body_status'] == 'not_fetched'
    assert by_ext['0000320193-26-000101']['can_fetch_body'] is True

    # Record success watermark before 429 test
    with Session() as s:
        st_before = s.scalar(
            select(ProfileRefreshState).where(
                ProfileRefreshState.profile_id == prof_a['id'],
                ProfileRefreshState.source == 'sec_edgar',
            )
        )
        assert st_before is not None
        saved_success_at = st_before.last_success_at
        saved_cov_to = st_before.coverage_to

    # 4. HTTP 429 rate-limited refresh: preserves Retry-After and NEVER advances success watermark!
    fixed_t4 = datetime(2027, 1, 3, 12, 0, 0, tzinfo=timezone.utc)
    current_clock[0] = fixed_t4
    r4 = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-refresh',
        json={'lookback_days': 90, 'overlap_days': 7, 'force': True},
    )
    assert r4.status_code == 202
    job4_id = r4.json()['id']

    def raise_429(_cik: str):
        raise OutboundHttpError(
            domain='sec',
            kind='rate_limited',
            safe_message='sec 上游触发限流（HTTP 429）',
            status_code=429,
            retry_after_sec=45.0,
            retryable=True,
        )

    assert research_jobs.run_research_job_once(
        job_id_filter=job4_id,
        fetch_sec_fn=raise_429,
    )
    j4 = client.get(f'/api/research/jobs/{job4_id}').json()
    assert j4['status'] == 'queued'
    assert j4['error_code'] == 'rate_limited'
    next_run = datetime.fromisoformat(j4['next_run_at'])
    assert int((next_run - fixed_t4).total_seconds()) == 45

    with Session() as s:
        st_after = s.scalar(
            select(ProfileRefreshState).where(
                ProfileRefreshState.profile_id == prof_a['id'],
                ProfileRefreshState.source == 'sec_edgar',
            )
        )
        assert st_after is not None
        assert st_after.status == 'failed'
        assert st_after.last_success_at == saved_success_at
        assert st_after.coverage_to == saved_cov_to
        assert '429' in (st_after.failure_reason or '')

    # Cancel job4 so it doesn't linger
    client.post(f'/api/research/jobs/{job4_id}/cancel')

    # 5. On-demand body fetch: untrusted HTML with XSS/script/external img stripped + malformed body detected
    orig_item_id = by_ext['0000320193-26-000101']['id']
    amend_item_id = by_ext['0000320193-26-000155']['id']

    # 5a. Safe plain-text extraction stripping script, style, img, iframe
    untrusted_html = (
        '<html><head><script>alert("xss")</script><style>body{display:none}</style></head>'
        '<body><h1>Form 10-K Annual Report</h1>'
        '<img src="https://tracker.evil.example/pixel.gif" onerror="alert(1)" />'
        '<iframe src="https://evil.example/frame"></iframe>'
        '<p>Acme Holdings filed its annual report for fiscal year ended September 30, 2026 '
        'with the U.S. Securities and Exchange Commission pursuant to Section 13.</p>'
        '</body></html>'
    )
    body_calls = [0]

    def fake_fetch_good(cik, acc, pdoc):
        body_calls[0] += 1
        return sec_client.sanitize_sec_filing_body(untrusted_html)

    monkeypatch.setattr(sec_client, 'fetch_sec_filing_body', fake_fetch_good)
    b_res = client.post(f'/api/news/evidences/{orig_item_id}/fetch-body')
    assert b_res.status_code == 200, b_res.text
    b_data = b_res.json()
    assert b_data['body_status'] == 'parsed'
    assert b_data['already_cached'] is False
    assert 'Form 10-K Annual Report' in b_data['body_excerpt']
    assert 'alert(' not in b_data['body_excerpt']
    assert '<script' not in b_data['body_excerpt'].lower()
    assert '<img' not in b_data['body_excerpt'].lower()
    assert 'tracker.evil.example' not in b_data['body_excerpt']
    assert body_calls[0] == 1

    # Cached second call performs ZERO external requests
    b_cached = client.post(f'/api/news/evidences/{orig_item_id}/fetch-body')
    assert b_cached.status_code == 200
    assert b_cached.json()['already_cached'] is True
    assert body_calls[0] == 1

    # 5b. Malformed / truncated body
    def fake_fetch_broken(cik, acc, pdoc):
        return sec_client.sanitize_sec_filing_body('<html><body><script>unclosed_bad_content')

    monkeypatch.setattr(sec_client, 'fetch_sec_filing_body', fake_fetch_broken)
    b_bad = client.post(f'/api/news/evidences/{amend_item_id}/fetch-body')
    assert b_bad.status_code == 200
    assert b_bad.json()['body_status'] in {'malformed', 'incomplete'}
    assert b_bad.json()['body_issues']

    # 6. Strict zero external network requests when reading overview, events, switching currency, paginating & viewing cached detail!
    def forbid_all_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request during read: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_all_outbound)
    assert client.get('/api/news/overview').status_code == 200
    p1 = client.get('/api/news/events?view=mainstream&currency=USD&limit=1').json()
    assert len(p1['items']) == 1 and p1['has_more'] is True
    p2 = client.get(f'/api/news/events?view=mainstream&currency=USD&limit=1&cursor={p1["next_cursor"]}').json()
    assert len(p2['items']) == 1
    assert client.get('/api/news/events?view=mainstream&currency=CNY').status_code == 200
    det_cached = client.get(f'/api/news/events/{ev_10k_id}').json()
    assert det_cached['auto_fetch_enabled'] is False
    cached_orig = next(e for e in det_cached['evidences'] if e['id'] == orig_item_id)
    assert cached_orig['body_status'] == 'parsed'
    assert 'Form 10-K Annual Report' in cached_orig['body_excerpt']


def test_n2_cross_owner_isolation_and_format_change_halt(client, monkeypatch):
    """Owner B cannot preview/confirm/refresh Owner A's profile; format change halts source without losing data."""
    monkeypatch.setattr(research_jobs, 'signal_research_job_ready', lambda: None)

    monkeypatch.setenv('LOCAL_OWNER', f'owner-n2-a-{uuid4().hex[:8]}')
    _, prof_a = _seed_us_holding(client, 'MSFT', 'Microsoft Corp', 'stock')
    pr = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-binding/preview',
        json={
            'version': prof_a['version'],
            'cik': '789019',
            'entity_kind': 'issuer',
            'manual_entity_name': 'Microsoft Corporation',
            'allow_network': False,
        },
    ).json()
    cf = client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-binding/confirm',
        json={
            'version': pr['version'],
            'cik': pr['cik'],
            'entity_kind': pr['entity_kind'],
            'entity_name': pr['entity_name'],
            'preview_token': pr['preview_token'],
            'source': pr['source'],
        },
    )
    assert cf.status_code == 200
    prof_a = cf.json()['profile']

    # Enqueue & trigger format_changed (broken filings.recent)
    rj = client.post(f'/api/news/profiles/{prof_a["id"]}/sec-refresh', json={})
    assert rj.status_code == 202
    jid = rj.json()['id']
    assert research_jobs.run_research_job_once(
        job_id_filter=jid,
        fetch_sec_fn=lambda cik: {'cik': cik, 'name': 'Microsoft Corporation', 'filings': {'recent': 'broken'}},
    )
    j_res = client.get(f'/api/research/jobs/{jid}').json()
    assert j_res['status'] == 'failed'
    assert j_res['error_code'] == 'format_changed'

    # Switch to Owner B -> cannot access Owner A's profile or job!
    monkeypatch.setenv('LOCAL_OWNER', f'owner-n2-b-{uuid4().hex[:8]}')
    assert client.post(
        f'/api/news/profiles/{prof_a["id"]}/sec-binding/preview',
        json={'version': prof_a['version'], 'cik': '789019', 'entity_kind': 'issuer', 'allow_network': False},
    ).status_code == 404
    assert client.post(f'/api/news/profiles/{prof_a["id"]}/sec-refresh', json={}).status_code == 404
    assert client.get(f'/api/research/jobs/{jid}').status_code == 404
