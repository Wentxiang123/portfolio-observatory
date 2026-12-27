"""N3 tests: 3-path deduplicated exposure (500 + 2000*5% = 6%), macro vs free tags,
historical vs current holdings fallback, market observation windows, rumor & secondary-report
gating, active verification on refresh failure, and contemporaneous review/calendar markers."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))

from app import db, main, news_events as ne, news_exposure as nx, pnl_calendar
from app.db import Session
from test_news_desk import batch, holding


@pytest.fixture
def client(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return TestClient(main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000))


def _bind_profile(client, *, symbol: str, display_name: str, asset_type: str = 'stock', market: str = 'US') -> tuple[str, dict]:
    hv = client.get('/api/dashboard/all').json()['holding_view']
    asset = next(a for a in hv['assets'] if a['symbol'] == symbol)
    akey = asset['key']
    up = client.post(
        '/api/instruments/profiles',
        json={
            'rows': [
                {
                    'client_row_id': f'p-{symbol}-{uuid4().hex[:6]}',
                    'asset_key': akey,
                    'display_name': display_name,
                    'asset_type': asset_type,
                    'market': market,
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
    return akey, up.json()['results'][0]['profile']


def test_n3_deduplicated_exposure_exact_6pct_and_same_etf_macro_no_double_count(client, monkeypatch):
    """Exact roadmap example: denominator=10,000, direct=500, ETF=2,000 with 5% constituent (=100)
    -> known exposure = (500 + 2000 * 5%) / 10000 = 6%, and same ETF hitting theme/macro enum adds 0."""
    # Seed exact 10,000 USD portfolio: N3APL=500, N3ETF=2000, N3MSF=7500
    assert batch(
        client,
        holding(currency='USD', symbol='N3APL', value='500', asset_type='stock', market='US'),
        holding(currency='USD', symbol='N3ETF', value='2000', asset_type='etf', market='US'),
        holding(currency='USD', symbol='N3MSF', value='7500', asset_type='stock', market='US'),
    ).status_code == 200

    aapl_key, aapl_prof = _bind_profile(client, symbol='N3APL', display_name='N3 Alpha Inc.', asset_type='stock')
    etf_key, etf_prof = _bind_profile(client, symbol='N3ETF', display_name='N3 Tech ETF', asset_type='etf')
    _msft_key, msft_prof = _bind_profile(client, symbol='N3MSF', display_name='N3 Beta Corp', asset_type='stock')

    # Give N3ETF confirmed standard exposure `us_tech_ai` + free tag `n3_theme`
    # Give N3MSF ONLY free tag `us_tech_ai` (NO confirmed standard exposure!)
    p_etf = client.put(
        f'/api/news/profiles/{etf_prof["id"]}/preferences',
        json={
            'version': etf_prof['version'],
            'tags': ['n3_theme', 'us_tech_ai'],
            'standard_exposures': ['us_tech_ai', 'us_equity_broad'],
            'bookmarks': [],
        },
    )
    assert p_etf.status_code == 200
    p_msft = client.put(
        f'/api/news/profiles/{msft_prof["id"]}/preferences',
        json={
            'version': msft_prof['version'],
            'tags': ['us_tech_ai', 'n3_theme'],
            'standard_exposures': [],
            'bookmarks': [],
        },
    )
    assert p_msft.status_code == 200

    # Import private constituent disclosure for N3ETF: N3APL = 5% (0.05), N3MSF = 7% (0.07) -> 88% undisclosed
    imp = client.post(
        '/api/analytics/constituents/import',
        json={
            'parent_key': etf_key,
            'report_date': '2026-12-01',
            'disclosed_at': '2026-12-05T12:00:00Z',
            'source': 'n3_test_disclosure',
            'items': [
                {'parent_key': etf_key, 'child_key': aapl_key, 'child_symbol': 'N3APL', 'child_name': 'N3 Alpha Inc.', 'weight': '0.05'},
                {'parent_key': etf_key, 'child_key': 'stock:US:USD:N3MSF', 'child_symbol': 'N3MSF', 'child_name': 'N3 Beta Corp', 'weight': '0.07'},
            ],
        },
    )
    assert imp.status_code == 200, imp.text

    # Ingest a public official N3APL event today that ALSO carries standard exposure `us_tech_ai`
    pub_t = db.now() - timedelta(minutes=10)
    with Session.begin() as s:
        ni, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'n3-aapl-6pct-{uuid4().hex[:8]}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/000032019326000888/n3apl-8k.htm',
            title='N3 Alpha Inc. Form 8-K',
            summary='Official SEC Form 8-K filing.',
            published_at=pub_t,
            evidence_locator={'form': '8-K', 'cik': '0000320193'},
            entity_key=aapl_key,
            entity_name='N3 Alpha Inc.',
        )
        ev, _ = ne.upsert_research_event(
            s,
            event_key=f'n3:aapl:6pct:{uuid4().hex[:8]}',
            subject_key=aapl_key,
            subject_name='N3 Alpha Inc.',
            market='US',
            currency='USD',
            event_type='sec_8_k',
            title='N3 Alpha Inc. 提交 8-K 公告',
            summary='Official filing with tech exposure tag.',
            occurred_at=pub_t,
            tags=['us_tech_ai', 'n3_theme'],
            payload={'standard_exposures': ['us_tech_ai']},
            evidence_links=[(ni.id, 'primary', True)],
        )
        ev_id = ev.id

    # Guard: strictly zero external network requests when querying detail/exposure!
    def forbid_outbound(self, request: httpx.Request):
        raise AssertionError(f'Unexpected outbound request: {request.url}')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', forbid_outbound)

    det = client.get(f'/api/news/events/{ev_id}?currency=USD')
    assert det.status_code == 200, det.text
    exp = det.json()['exposure']
    assert exp is not None
    assert Decimal(exp['denominator_value']) == Decimal('10000')
    assert Decimal(exp['direct_exposure_value']) == Decimal('500')
    assert Decimal(exp['lookthrough_exposure_value']) == Decimal('100')
    assert Decimal(exp['known_exposure_value']) == Decimal('600')
    assert Decimal(exp['known_exposure_ratio']) == Decimal('0.06')
    # Same ETF hitting `us_tech_ai` MUST add 0 (deduplicated=True)!
    assert Decimal(exp['macro_channel_value']) == Decimal('0')
    macro_paths = [p for p in exp['paths'] if p['path_type'] == 'macro_channel']
    assert len(macro_paths) == 1
    assert macro_paths[0]['holding_symbol'] == 'N3ETF'
    assert macro_paths[0]['deduplicated'] is True
    assert Decimal(macro_paths[0]['effective_value']) == Decimal('0')
    # Free-tag-only N3MSF must NOT appear in macro_channel paths!
    assert all(p['holding_symbol'] != 'N3MSF' for p in exp['paths'])
    # Undisclosed share on N3ETF (2000 * 88% = 1760 -> 17.6%) explicitly surfaced
    assert Decimal(exp['undisclosed_value']) == Decimal('1760')
    assert Decimal(exp['undisclosed_ratio']) == Decimal('0.176')
    assert '不能解释为预期损失' in exp['correlation_disclaimer']

    # Also test pure macro event (no direct/look-through company target):
    # N3ETF hits BOTH `us_tech_ai` and `us_equity_broad` -> deduplicated ONCE (2000, NOT 4000)!
    # N3MSF only has free tag `us_tech_ai` -> contributes 0!
    with Session.begin() as s:
        ni_m, _ = ne.ingest_public_news_evidence(
            s,
            source='fed_official',
            external_id=f'n3-macro-{uuid4().hex[:8]}',
            canonical_url='https://www.federalreserve.gov/newsevents/pressreleases/monetary20261227a.htm',
            title='FOMC Policy Statement',
            summary='Official FOMC monetary policy statement.',
            published_at=pub_t,
            evidence_locator={'release': 'FOMC-2026-12'},
            entity_key='macro:us_tech_ai',
            entity_name='US Tech & Broad Equity Macro',
        )
        ev_m, _ = ne.upsert_research_event(
            s,
            event_key=f'n3:macro:{uuid4().hex[:8]}',
            subject_key='macro:us_tech_ai',
            subject_name='US Tech & Broad Equity Macro',
            market='US',
            currency='USD',
            event_type='macro_policy',
            title='美联储流动性与科技板块观察',
            summary='Official macro statement.',
            occurred_at=pub_t,
            tags=['us_tech_ai', 'us_equity_broad'],
            payload={'standard_exposures': ['us_tech_ai', 'us_equity_broad']},
            evidence_links=[(ni_m.id, 'primary', True)],
        )
        ev_m_id = ev_m.id

    m_exp = client.get(f'/api/news/events/{ev_m_id}/exposure?currency=USD').json()
    assert Decimal(m_exp['known_exposure_value']) == Decimal('2000')
    assert Decimal(m_exp['known_exposure_ratio']) == Decimal('0.2')
    assert len(m_exp['paths']) == 1
    assert m_exp['paths'][0]['holding_symbol'] == 'N3ETF'
    assert m_exp['paths'][0]['path_type'] == 'macro_channel'


def test_n3_observation_windows_historical_fallback_and_original_vs_revised_values(client):
    """Test US after-hours next-session, CN fund official NAV, Crypto 24h window, historical fallback label,
    pre-event scheduled scope, and original vs revised value preservation."""
    assert batch(
        client,
        holding(currency='USD', symbol='N3NVD', value='4000', asset_type='stock', market='US'),
    ).status_code == 200
    nvda_key, _ = _bind_profile(client, symbol='N3NVD', display_name='N3 Semi Corp', asset_type='stock')

    # 1. US after-hours Friday 2026-11-06 17:30 ET (22:30 UTC) -> next full US trading session Monday 2026-11-09!
    us_after_hours = datetime(2026, 11, 6, 22, 30, 0, tzinfo=timezone.utc)
    us_rev_t = datetime(2026, 11, 7, 14, 0, 0, tzinfo=timezone.utc)
    with Session.begin() as s:
        ni1, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'n3-nvda-orig-{uuid4().hex[:8]}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/1045810/000104581026000010/nvda-8k.htm',
            title='NVIDIA 8-K Original',
            summary='Initial release.',
            published_at=us_after_hours,
            evidence_locator={'form': '8-K', 'cik': '0001045810'},
            entity_key=nvda_key,
            entity_name='NVIDIA Corp',
            payload={'reported_metrics': [{'label': 'Q3 营收', 'value': '35.1', 'unit': 'B USD', 'previous_value': '30.0'}]},
        )
        ni2, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'n3-nvda-amd-{uuid4().hex[:8]}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/1045810/000104581026000011/nvda-8ka.htm',
            title='NVIDIA 8-K/A Revised',
            summary='Amended footnote.',
            published_at=us_rev_t,
            evidence_locator={'form': '8-K/A', 'cik': '0001045810'},
            entity_key=nvda_key,
            entity_name='NVIDIA Corp',
            correction_status='amended',
            supersedes_item_id=ni1.id,
            payload={'reported_metrics': [{'label': 'Q3 营收', 'value': '35.2', 'unit': 'B USD'}]},
        )
        ek = f'n3:nvda:8k:{uuid4().hex[:8]}'
        ne.upsert_research_event(
            s,
            event_key=ek,
            subject_key=nvda_key,
            subject_name='NVIDIA Corp',
            market='US',
            currency='USD',
            event_type='sec_8_k',
            title='NVIDIA 盘后 8-K 公告',
            summary='Initial release.',
            occurred_at=us_after_hours,
            evidence_links=[(ni1.id, 'primary', True)],
        )
        ev_us, _ = ne.upsert_research_event(
            s,
            event_key=ek,
            subject_key=nvda_key,
            subject_name='NVIDIA Corp',
            market='US',
            currency='USD',
            event_type='sec_8_k',
            title='NVIDIA 盘后 8-K/A 修订公告',
            summary='Amended footnote.',
            occurred_at=us_after_hours,
            evidence_links=[(ni2.id, 'amendment', False)],
        )
        ev_us_id = ev_us.id

        # 2. CN off-exchange fund event at 16:00 BJ (after 15:00 cutoff on Fri 2026-11-06) -> Mon 2026-11-09 official NAV
        cn_after_15 = datetime(2026, 11, 6, 8, 0, 0, tzinfo=timezone.utc)  # 16:00 BJ
        ev_cn = db.ResearchEvent(
            id=db.uid(),
            event_key=f'n3:cnfund:{uuid4().hex[:8]}',
            subject_key='fund:FUND_CN:CNY:000001',
            subject_name='华夏成长混合',
            market='FUND_CN',
            currency='CNY',
            event_type='fund_notice',
            title='基金分红公告',
            occurred_at=cn_after_15,
            status='published',
            quality_status='passed',
            quality_issues=[],
        )
        obs_cn = nx.compute_observation_window(ev_cn, effective_published_at=cn_after_15)
        assert obs_cn.rule == 'cn_fund_official_nav'
        assert obs_cn.observation_date_bj == '2026-11-09'

        # 3. Crypto 24h observation window
        ev_cr = db.ResearchEvent(
            id=db.uid(),
            event_key=f'n3:crypto:{uuid4().hex[:8]}',
            subject_key='crypto:CRYPTO:USD:BTC',
            subject_name='Bitcoin',
            market='CRYPTO',
            currency='USD',
            event_type='protocol_upgrade',
            title='Bitcoin Core Release',
            occurred_at=cn_after_15,
            status='published',
            quality_status='passed',
            quality_issues=[],
        )
        obs_cr = nx.compute_observation_window(ev_cr, effective_published_at=cn_after_15)
        assert obs_cr.rule == 'crypto_24h_window'
        assert obs_cr.window_start_utc is not None and obs_cr.window_end_utc is not None

        # 4. Pre-event scheduled scope
        sched_t = db.now() + timedelta(days=5)
        ni_sc, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'n3-sched-{uuid4().hex[:8]}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/1045810/000104581026000099/sched.htm',
            title='NVIDIA Earnings Schedule',
            summary='Scheduled earnings release.',
            published_at=db.now() - timedelta(minutes=5),
            evidence_locator={'schedule': 'Q4'},
            entity_key=nvda_key,
            entity_name='NVIDIA Corp',
        )
        ev_sc, _ = ne.upsert_research_event(
            s,
            event_key=f'n3:sched:{uuid4().hex[:8]}',
            subject_key=nvda_key,
            subject_name='NVIDIA Corp',
            market='US',
            currency='USD',
            event_type='earnings_schedule',
            title='NVIDIA 财报发布计划',
            summary='Scheduled release.',
            scheduled_at=sched_t,
            status='scheduled',
            evidence_links=[(ni_sc.id, 'schedule_source', True)],
        )
        ev_sc_id = ev_sc.id

    # Verify US after-hours observation window + historical fallback label + original vs revised values!
    det_us = client.get(f'/api/news/events/{ev_us_id}?currency=USD').json()
    assert det_us['observation_window']['rule'] == 'us_after_hours_next_session'
    assert det_us['observation_window']['observation_date_bj'] == '2026-11-09'
    assert det_us['exposure']['holdings_basis'] == 'current_holdings_fallback'
    assert '按当前持仓关联' in det_us['exposure']['holdings_basis_label']
    assert len(det_us['value_records']) == 1
    assert det_us['value_records'][0]['original_value'] == '35.1'
    assert det_us['value_records'][0]['revised_value'] == '35.2'
    assert det_us['value_records'][0]['previous_value'] == '30.0'

    # Verify pre-event scheduled scope
    det_sc = client.get(f'/api/news/events/{ev_sc_id}?currency=USD').json()
    assert det_sc['observation_window']['rule'] == 'scheduled_pre_event'
    assert det_sc['exposure']['is_pre_event_scope'] is True
    assert Decimal(det_sc['exposure']['known_exposure_value']) == Decimal('4000')


def test_n3_rumor_exclusion_secondary_gate_refresh_failure_and_review_calendar_markers(client):
    """High-relevance unverified rumor & secondary report without original evidence NEVER enter mainstream;
    refresh failure explicitly says unable_to_verify_refresh_failed; weekly/monthly review & PnL calendar
    attach contemporaneous non-causal event markers."""
    assert batch(
        client,
        holding(currency='USD', symbol='N3GOG', value='5000', asset_type='stock', market='US'),
    ).status_code == 200
    goog_key, goog_prof = _bind_profile(client, symbol='N3GOG', display_name='N3 Cloud Corp', asset_type='stock')
    owner_id = client.get('/api/news/overview').json()['owner_fingerprint']
    assert owner_id

    pub_t = datetime(2026, 11, 10, 15, 0, 0, tzinfo=timezone.utc)  # 10:00 ET regular session 2026-11-10
    with Session.begin() as s:
        # 1. High-relevance unverified rumor -> degraded, excluded from mainstream
        ni_rumor, _ = ne.ingest_public_news_evidence(
            s,
            source='social_rumor',
            external_id=f'n3-rumor-{uuid4().hex[:8]}',
            canonical_url='https://news.example.com/rumor-goog',
            title='Unverified Rumor About GOOG Split',
            summary='Unverified market chatter.',
            published_at=pub_t,
            evidence_locator={'post_id': 'r1'},
            entity_key=goog_key,
            entity_name='Alphabet Inc.',
            is_official=False,
            payload={'is_rumor': True, 'verification_status': 'unverified'},
        )
        assert ni_rumor.quality_status == 'degraded'
        assert 'unverified_rumor_excluded_from_mainstream' in ni_rumor.quality_issues
        ev_rumor, _ = ne.upsert_research_event(
            s,
            event_key=f'n3:rumor:{uuid4().hex[:8]}',
            subject_key=goog_key,
            subject_name='Alphabet Inc.',
            market='US',
            currency='USD',
            event_type='rumor',
            title='未核实高相关传闻',
            summary='Unverified chatter.',
            occurred_at=pub_t,
            evidence_links=[(ni_rumor.id, 'primary', True)],
        )
        ev_rumor_id = ev_rumor.id

        # 2. Secondary report WITHOUT original evidence link -> degraded, excluded from mainstream
        ni_sec_bad, _ = ne.ingest_public_news_evidence(
            s,
            source='finance_media',
            external_id=f'n3-secbad-{uuid4().hex[:8]}',
            canonical_url='https://media.example.com/article-1',
            title='Secondary commentary without original filing link',
            summary='Commentary without linking SEC source.',
            published_at=pub_t,
            evidence_locator={'article_id': 'a1'},
            entity_key=goog_key,
            entity_name='Alphabet Inc.',
            is_official=False,
            payload={'is_secondary_report': True},
        )
        assert ni_sec_bad.quality_status == 'degraded'
        assert 'secondary_missing_original_evidence' in ni_sec_bad.quality_issues

        # 3. Secondary report WITH valid original evidence HTTPS link & new verifiable fact -> passed!
        ni_sec_ok, _ = ne.ingest_public_news_evidence(
            s,
            source='finance_media',
            external_id=f'n3-secok-{uuid4().hex[:8]}',
            canonical_url='https://media.example.com/article-2',
            title='Verified secondary breakdown citing SEC 8-K',
            summary='Independent cross-check of segment disclosure citing official SEC 8-K.',
            published_at=pub_t,
            evidence_locator={
                'article_id': 'a2',
                'original_evidence_url': 'https://www.sec.gov/Archives/edgar/data/1652044/000165204426000010/goog-8k.htm',
            },
            entity_key=goog_key,
            entity_name='Alphabet Inc.',
            is_official=False,
            payload={'is_secondary_report': True, 'new_verifiable_fact': 'Segment cloud backlog table cited.'},
        )
        assert ni_sec_ok.quality_status == 'passed'
        ev_ok, _ = ne.upsert_research_event(
            s,
            event_key=f'n3:ok:{uuid4().hex[:8]}',
            subject_key=goog_key,
            subject_name='Alphabet Inc.',
            market='US',
            currency='USD',
            event_type='sec_8_k',
            title='Alphabet 8-K 同期官方事件',
            summary='Verified filing.',
            occurred_at=pub_t,
            evidence_links=[(ni_sec_ok.id, 'primary', True)],
        )
        ev_ok_id = ev_ok.id

        # Record a failed refresh state for GOOG profile (preserving old last_success_at)
        real_owner = s.get(db.ResearchProfile, goog_prof['id']).owner_id
        ne.record_profile_refresh_state(
            s,
            real_owner,
            goog_prof['id'],
            source='sec_edgar',
            status='ok_no_new',
            last_success_at=datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc),
            coverage_from=datetime(2026, 8, 10, 0, 0, tzinfo=timezone.utc),
            coverage_to=datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc),
        )
        ne.record_profile_refresh_state(
            s,
            real_owner,
            goog_prof['id'],
            source='sec_edgar',
            status='failed',
            failure_reason='HTTP 429 rate limited',
        )

        # Seed a minimal November 2026 calendar month for review & calendar checks
        for idx in range(5):
            d = date(2026, 11, 9) + timedelta(days=idx)
            doc = {
                'schema': 3,
                'currency': 'USD',
                'date': d.isoformat(),
                'timezone': 'Asia/Shanghai',
                'status': 'final',
                'calculation_version': 2,
                'ledger_version': None,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': '5000',
                'closing_total': '5000',
                'net_flow': '0',
                'net_pnl': '0',
                'pnl': '0',
                'unattributed_pnl': '0',
                'ledger_components': {
                    'trade_fees': '0',
                    'dividends': '0',
                    'standalone_fees': '0',
                    'withholding_tax': '0',
                    'opening_cash': '0',
                },
                'assets': [
                    {
                        'asset_key': goog_key,
                        'symbol': 'GOOG',
                        'asset_type': 'stock',
                        'market': 'US',
                        'status': 'ok',
                        'market_value': '5000',
                        'pnl': '0',
                    }
                ],
            }
            s.add(db.Setting(key=pnl_calendar.day_setting_key(real_owner, 'USD', d.isoformat()), value=doc))

    # Rumor must NOT enter mainstream list!
    mainstream = client.get('/api/news/events?view=mainstream&currency=USD').json()
    mainstream_ids = {it['id'] for it in mainstream['items']}
    assert ev_rumor_id not in mainstream_ids
    assert ev_ok_id in mainstream_ids

    # Active verification on rumor when refresh failed -> explicitly says unable_to_verify_refresh_failed!
    rumor_det = client.get(f'/api/news/events/{ev_rumor_id}?currency=USD').json()
    assert rumor_det['verification_summary']['status'] == 'unable_to_verify_refresh_failed'
    assert '无法核验' in rumor_det['verification_summary']['status_label']
    assert 'sec_edgar' in rumor_det['verification_summary']['checked_sources']
    assert rumor_det['verification_summary']['last_success_at'] is not None

    # Weekly/Monthly Review includes contemporaneous non-causal event marker (NOT rumor!)
    rev = client.get('/api/analytics/review?from=2026-11-09&to=2026-11-13&currency=USD&granularity=week')
    assert rev.status_code == 200, rev.text
    rev_data = rev.json()['data']
    assert '共现不代表因果' in rev_data['contemporaneous_events_disclaimer']
    c_ids = [ce['event_id'] for ce in rev_data['contemporaneous_events']]
    assert ev_ok_id in c_ids
    assert ev_rumor_id not in c_ids
    ok_marker = next(ce for ce in rev_data['contemporaneous_events'] if ce['event_id'] == ev_ok_id)
    assert ok_marker['date_bj'] == '2026-11-10'
    assert ok_marker['note'] == '同期事件标记（共现不代表因果）'
    # Historical calendar exists on 2026-11-10 -> uses historical_as_of holdings!
    assert '历史持仓' in ok_marker['holdings_basis_label']

    # PnL Calendar month & day endpoints include contemporaneous markers with non-causation disclaimer!
    cal_m = client.get('/api/calendar/month?month=2026-11&currency=USD')
    assert cal_m.status_code == 200, cal_m.text
    assert ev_ok_id in [e['event_id'] for e in cal_m.json()['contemporaneous_events_by_date'].get('2026-11-10', [])]
    assert '共现不代表因果' in cal_m.json()['contemporaneous_events_disclaimer']

    cal_d = client.get('/api/calendar/day?date=2026-11-10&currency=USD')
    assert cal_d.status_code == 200, cal_d.text
    assert ev_ok_id in [e['event_id'] for e in cal_d.json()['contemporaneous_events']]
    assert '共现不代表因果' in cal_d.json()['contemporaneous_events_disclaimer']
