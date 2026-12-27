"""Batch 3 regression tests: independent ETF disclosures, historical look-through holdings alignment & backfill fetch_prices dedup."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, main, pnl_calendar, research_jobs as jobs
from app.analytics import backfill as bf, lookthrough as lt_mod, price_evidence as pe
from test_a5_lookthrough_scenario_vol import (
    _seed_cash,
    _seed_daily_calendar_snapshot,
    _seed_manual_holding,
)


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


# ---------------------------------------------------------------------------
# 1. ETF Independent Disclosures & Explicit Unknown Shares
# ---------------------------------------------------------------------------

def test_batch3_etf_static_catalog_never_shares_weights_across_funds(owner):
    """SPY/VOO/IVV, QQQ/QQQM, SGOV/BIL must NEVER share static weights; funds without independent disclosure show 100% unknown share."""
    lt_mod.load_static_constituent_catalog.cache_clear()
    catalog = lt_mod.load_static_constituent_catalog()

    # Verify independent single-fund disclosures exist for SPY, QQQ, SGOV only — NEVER aliased to VOO/IVV/QQQM/BIL!
    assert 'etf:US:USD:SPY' in catalog and 'stock:US:USD:SPY' in catalog
    assert 'etf:US:USD:QQQ' in catalog and 'stock:US:USD:QQQ' in catalog
    assert 'etf:US:USD:SGOV' in catalog and 'stock:US:USD:SGOV' in catalog
    for unverified in ('VOO', 'IVV', 'QQQM', 'BIL'):
        assert f'etf:US:USD:{unverified}' not in catalog
        assert f'stock:US:USD:{unverified}' not in catalog

    # Verify each static disclosure carries fund-specific provenance, traceable URL, and conservative verified_at visibility
    raw_static = json.loads(lt_mod.STATIC_SNAPSHOT_PATH.read_text(encoding='utf-8'))
    raw_by_parent = {s['parent_key']: s for s in raw_static['snapshots']}
    assert raw_by_parent['etf:US:USD:SPY']['source_url'] == 'https://www.ssga.com/library-content/products/factsheets/etfs/us/factsheet-us-en-spy.pdf'
    assert raw_by_parent['etf:US:USD:QQQ']['source_url'] == 'https://www.invesco.com/us-rest/contentdetail?contentId=841e411c-a1eb-4541-8cb8-0fa603abea81&dnsName=us'
    assert raw_by_parent['etf:US:USD:SGOV']['source_url'] == 'https://www.ishares.com/us/literature/fact-sheet/sgov-ishares-0-3-month-treasury-bond-etf-fund-fact-sheet-en-us.pdf'

    expected_disclosed = datetime(2026, 12, 27, 6, 47, 26, tzinfo=timezone.utc)
    spy_entry = catalog['etf:US:USD:SPY'][0]
    qqq_entry = catalog['etf:US:USD:QQQ'][0]
    sgov_entry = catalog['etf:US:USD:SGOV'][0]
    assert spy_entry.issuer and spy_entry.fund_name and 'SPY' in spy_entry.source.upper()
    assert qqq_entry.issuer and qqq_entry.fund_name and 'QQQ' in qqq_entry.source.upper()
    assert sgov_entry.issuer and sgov_entry.fund_name and 'SGOV' in sgov_entry.source.upper()
    assert spy_entry.disclosed_at == expected_disclosed
    assert qqq_entry.disclosed_at == expected_disclosed
    assert sgov_entry.disclosed_at == expected_disclosed

    assert {c[1]: c[3] for c in spy_entry.children} == {
        'NVDA': Decimal('0.0838'),
        'AAPL': Decimal('0.0737'),
        'MSFT': Decimal('0.0577'),
        'AMZN': Decimal('0.0371'),
        'GOOGL': Decimal('0.0306'),
        'AVGO': Decimal('0.0253'),
        'GOOG': Decimal('0.0246'),
        'META': Decimal('0.0242'),
        'MU': Decimal('0.0182'),
        'TSLA': Decimal('0.0152'),
    }
    assert {c[1]: c[3] for c in qqq_entry.children} == {
        'NVDA': Decimal('0.0833'),
        'AAPL': Decimal('0.0735'),
        'MSFT': Decimal('0.0576'),
        'MU': Decimal('0.0502'),
        'AMD': Decimal('0.0417'),
        'AMZN': Decimal('0.0407'),
        'META': Decimal('0.0326'),
        'GOOGL': Decimal('0.0305'),
        'GOOG': Decimal('0.0285'),
        'TSLA': Decimal('0.0282'),
    }
    # SGOV discloses ONLY asset-class category U.S. Treasury Debt 99.46% (NOT a specific bond); remainder 0.54% unknown
    assert len(sgov_entry.children) == 1
    assert sgov_entry.children[0][0] == 'category:US:USD:US_TREASURY_DEBT'
    assert sgov_entry.children[0][2] == 'U.S. Treasury Debt'
    assert sgov_entry.children[0][3] == Decimal('0.9946')

    # Hold VOO ($2000), IVV ($1500), QQQM ($1000), BIL ($500) alongside SPY ($1000) and AAPL ($500)
    with db.Session.begin() as s:
        acct = f'acct_etf_{uuid4().hex[:6]}'
        for sym, val, atype in [
            ('SPY', '1000', 'etf'),
            ('VOO', '2000', 'etf'),
            ('IVV', '1500', 'etf'),
            ('QQQM', '1000', 'etf'),
            ('BIL', '500', 'etf'),
            ('AAPL', '500', 'stock'),
        ]:
            _seed_manual_holding(s, owner, acct, currency='USD', symbol=sym, value=val, asset_type=atype, market='US')

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    resp = client.get('/api/analytics/lookthrough', params={'currency': 'USD'})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['weight_conserved'] is True
    assert Decimal(body['valued_market_value']) == Decimal('6500')

    # Only SPY's disclosure was used (NEVER applied to VOO/IVV/QQQM/BIL!)
    used_parents = {lt_mod.extract_symbol_from_key(d['parent_key']) for d in body['disclosures_used']}
    assert used_parents == {'SPY'}

    # VOO, IVV, QQQM, BIL MUST all appear in undisclosed_items with 100% unknown share!
    undis_by_sym = {u['parent_symbol']: u for u in body['undisclosed_items']}
    for sym, expected_val in [('VOO', '2000'), ('IVV', '1500'), ('QQQM', '1000'), ('BIL', '500')]:
        assert sym in undis_by_sym, f'{sym} missing from undisclosed_items'
        assert Decimal(undis_by_sym[sym]['undisclosed_weight']) == Decimal('1')
        assert Decimal(undis_by_sym[sym]['undisclosed_value']) == Decimal(expected_val)
        assert '未知份额' in undis_by_sym[sym]['reason']

    # AAPL exposure = $500 direct + SPY $1000 * 7.37% = $573.7 (ZERO contribution from VOO/IVV/QQQM!)
    aapl = next(e for e in body['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl['direct_value']) == Decimal('500')
    assert Decimal(aapl['lookthrough_value']) == Decimal('73.7')
    assert Decimal(aapl['total_value']) == Decimal('573.7')

    # Importing a private CSV for VOO ONLY unlocks VOO while IVV/QQQM/BIL stay 100% unknown!
    imp = client.post(
        '/api/analytics/constituents/import',
        json={
            'items': [
                {
                    'parent_key': 'etf:US:USD:VOO',
                    'child_key': 'stock:US:USD:AAPL',
                    'child_symbol': 'AAPL',
                    'child_name': 'Apple Inc.',
                    'weight': '0.0725',
                    'report_date': '2026-09-30',
                    'disclosed_at': '2026-10-20T00:00:00Z',
                }
            ],
            'source': 'vanguard_voo_csv',
        },
    )
    assert imp.status_code == 200, imp.text

    resp2 = client.get('/api/analytics/lookthrough', params={'currency': 'USD'}).json()
    assert resp2['weight_conserved'] is True
    # AAPL = $500 direct + SPY $73.7 + VOO ($2000 * 0.0725 = $145) = $718.7
    aapl2 = next(e for e in resp2['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl2['total_value']) == Decimal('718.7')
    # IVV still 100% undisclosed ($1500), VOO remainder is 92.75% ($1855)
    undis2 = {u['parent_symbol']: u for u in resp2['undisclosed_items']}
    assert Decimal(undis2['IVV']['undisclosed_weight']) == Decimal('1')
    assert Decimal(undis2['VOO']['undisclosed_value']) == Decimal('1855')


# ---------------------------------------------------------------------------
# 2. Point-in-Time Historical Holdings & Look-Through Alignment
# ---------------------------------------------------------------------------

def test_batch3_historical_lookthrough_aligns_holdings_and_disclosures_and_refuses_current_fallback(owner, monkeypatch):
    """Historical as_of must align BOTH holdings and disclosures to as_of, and refuse substituting current holdings."""
    fixed_today = date(2026, 12, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # Today (2026-12-20): owner holds ONLY MSFT $5000 (completely different from past!)
    with db.Session.begin() as s:
        acct = f'acct_hist_{uuid4().hex[:6]}'
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='MSFT', value='5000', asset_type='stock', market='US')
        _seed_cash(s, owner, 'USD', '1000')

        # Historical calendar on 2026-09-15: owner held AAPL $1000 + HISTETF $2000 + $7000 cash (closing 10000)
        _seed_daily_calendar_snapshot(
            s,
            owner,
            'USD',
            '2026-09-15',
            closing_total='10000',
            assets=[
                {'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'asset_type': 'stock', 'market': 'US', 'market_value': '1000', 'status': 'ok'},
                {'asset_key': 'stock:US:USD:HISTETF', 'symbol': 'HISTETF', 'asset_type': 'etf', 'market': 'US', 'market_value': '2000', 'status': 'ok'},
            ],
            ledger_version=1,
        )

    # Import two disclosures for HISTETF:
    # Q2 disclosed 2026-08-01: AAPL 10%
    # Q3 disclosed 2026-10-15: AAPL 25% (MUST NOT leak into 2026-09-15!)
    for rd, da, w in [
        ('2026-06-30', '2026-08-01T00:00:00Z', '0.10'),
        ('2026-09-30', '2026-10-15T00:00:00Z', '0.25'),
    ]:
        r = client.post(
            '/api/analytics/constituents/import',
            json={
                'items': [
                    {
                        'parent_key': 'etf:US:USD:HISTETF',
                        'child_key': 'stock:US:USD:AAPL',
                        'child_symbol': 'AAPL',
                        'weight': w,
                        'report_date': rd,
                        'disclosed_at': da,
                    }
                ],
                'source': 'hist_pit',
            },
        )
        assert r.status_code == 200

    # 2a. Historical query as_of=2026-09-15 -> uses 2026-09-15 holdings (AAPL $1000 + HISTETF $2000, NO MSFT!) + Q2 (10%)!
    lt_hist = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-09-15'}).json()
    assert lt_hist['historical_holdings_available'] is True
    assert lt_hist['holdings_source'] == 'daily_calendar'
    assert lt_hist['holdings_as_of'] == '2026-09-15'
    assert Decimal(lt_hist['valued_market_value']) == Decimal('3000')
    assert Decimal(lt_hist['cash']) == Decimal('7000')
    assert not any(e['symbol'] == 'MSFT' for e in lt_hist['exposures'])
    aapl_h = next(e for e in lt_hist['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl_h['direct_value']) == Decimal('1000')
    assert Decimal(aapl_h['lookthrough_value']) == Decimal('200')  # 2000 * 10% (Q2, NOT Q3!)
    assert Decimal(aapl_h['total_value']) == Decimal('1200')

    # 2b. Unrecoverable historical date (2026-07-01 has no calendar & no historical anchor) -> MUST NOT fall back to today's MSFT $5000!
    lt_unrec = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-07-01'}).json()
    assert lt_unrec['status'] == 'unavailable'
    assert lt_unrec['historical_holdings_available'] is False
    assert lt_unrec['holdings_source'] == 'unavailable'
    assert lt_unrec['historical_holdings_reason'] == 'historical_holdings_unrecoverable'
    assert lt_unrec['exposures'] == []
    assert Decimal(lt_unrec['valued_market_value']) == Decimal('0')
    assert any('未用当前持仓替代历史结果' in w for w in lt_unrec['warnings'])

    # Scenario with unrecoverable historical as_of MUST ALSO refuse substituting current MSFT holdings!
    sc_unrec = client.post(
        '/api/analytics/scenario',
        json={
            'currency': 'USD',
            'mode': 'lookthrough',
            'as_of': '2026-07-01',
            'shocks': [{'target_key': 'stock:US:USD:MSFT', 'shock_pct': '-10'}],
        },
    ).json()
    assert sc_unrec['historical_holdings_available'] is False
    assert sc_unrec['holdings_source'] == 'unavailable'
    assert sc_unrec['buckets'] == []
    assert Decimal(sc_unrec['total_delta']) == Decimal('0')
    assert any('未用当前持仓替代历史结果' in w for w in sc_unrec['warnings'])

    # 2c. Stale historical calendar (bump ledger_version without updating 2026-09-15 doc) -> refused cleanly!
    with db.Session.begin() as s:
        s.get(db.Setting, f'ledger:{owner}').value = {'n': 2}
    lt_stale = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-09-15'}).json()
    assert lt_stale['status'] == 'unavailable'
    assert lt_stale['historical_holdings_available'] is False
    assert lt_stale['historical_holdings_reason'] == 'stale_historical_snapshot'
    assert lt_stale['exposures'] == []

    # 2d. Future as_of rejected with 422!
    r_fut = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-12-25'})
    assert r_fut.status_code == 422


def test_batch3_historical_lookthrough_recovers_via_readonly_replay_when_calendar_missing(owner, monkeypatch):
    """When no calendar doc exists for historical as_of, pure read-only replay from ledger + cached price bars recovers exact holdings."""
    fixed_today = date(2026, 12, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)

    target_d = date(2026, 8, 18)  # Tuesday
    prev_d = date(2026, 8, 17)    # Monday

    with db.Session.begin() as s:
        acct_id = f'acct_rep_{uuid4().hex[:6]}'
        batch_id = f'batch_rep_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))
        s.add(
            db.Instrument(
                owner_id=owner,
                account_id=acct_id,
                symbol='SPY',
                currency='USD',
                asset_type='stock',
                market='US',
                provider_symbol='SPY',
                enabled=1,
            )
        )
        s.add(
            db.Batch(
                id=batch_id,
                owner_id=owner,
                account_id=acct_id,
                filename='replay_hist.csv',
                sha256=uuid4().hex,
                storage_key='replay_hist.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        # Opening cash $3000 on 2026-08-17, buy 10 shares of SPY @ $100 on 2026-08-17 -> cash $2000, 10 SPY
        # Later on 2026-11-01 sell all 10 SPY @ $120 -> today owner holds 0 SPY!
        for sid, dt, kind, sym, qty, px in [
            ('op-cash', datetime(2026, 8, 17, 1, 0, tzinfo=timezone.utc), 'OPENING', 'USD', Decimal('3000'), Decimal('1')),
            ('buy-spy', datetime(2026, 8, 17, 2, 0, tzinfo=timezone.utc), 'BUY', 'SPY', Decimal('10'), Decimal('100')),
            ('sell-spy', datetime(2026, 11, 2, 2, 0, tzinfo=timezone.utc), 'SELL', 'SPY', Decimal('10'), Decimal('120')),
        ]:
            s.add(
                db.Event(
                    id=str(uuid4()),
                    owner_id=owner,
                    account_id=acct_id,
                    batch_id=batch_id,
                    source_id=sid,
                    occurred_at=dt,
                    kind=kind,
                    symbol=sym,
                    currency='USD',
                    quantity=qty,
                    price=px,
                    fee=Decimal('0'),
                    fee_currency='USD',
                    active=1,
                    evidence={},
                )
            )
        # Seed cached historical price bars for SPY on 2026-08-17 ($100) and 2026-08-18 ($110) -> market value on 08-18 = $1100
        pe.persist_price_bars(
            s,
            [
                pe.PriceBarRecord(market='US', symbol='SPY', trading_date=prev_d, business_date_bj=prev_d, price_basis='unadjusted_close', source='synthetic', close_price=Decimal('100'), currency='USD'),
                pe.PriceBarRecord(market='US', symbol='SPY', trading_date=target_d, business_date_bj=target_d, price_basis='unadjusted_close', source='synthetic', close_price=Decimal('110'), currency='USD'),
            ],
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    # Import SPY disclosure disclosed BEFORE 2026-08-18 (AAPL 10%)
    r_imp = client.post(
        '/api/analytics/constituents/import',
        json={
            'items': [
                {
                    'parent_key': 'etf:US:USD:SPY',
                    'child_key': 'stock:US:USD:AAPL',
                    'child_symbol': 'AAPL',
                    'weight': '0.10',
                    'report_date': '2026-06-30',
                    'disclosed_at': '2026-07-15T00:00:00Z',
                }
            ],
            'source': 'spy_q2_private',
        },
    )
    assert r_imp.status_code == 200

    # Strict read-only SQL & zero-network guard during replay lookthrough!
    orig_send = httpx.Client.send

    def _no_net(self, req, *a, **kw):
        if req.url.host != 'testserver':
            raise AssertionError(f'Unexpected outbound request: {req.url}')
        return orig_send(self, req, *a, **kw)

    monkeypatch.setattr(httpx.Client, 'send', _no_net)
    sqls: list[str] = []

    def _on_sql(conn, cursor, stmt, params, ctx, many):
        sqls.append(stmt.strip().upper())

    event.listen(db.engine, 'before_cursor_execute', _on_sql)
    try:
        lt_rep = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': target_d.isoformat()}).json()
    finally:
        event.remove(db.engine, 'before_cursor_execute', _on_sql)

    assert all(s.split()[0] in {'SELECT', 'SHOW', 'SET', 'BEGIN'} for s in sqls)
    assert lt_rep['historical_holdings_available'] is True
    assert lt_rep['holdings_source'] == 'historical_replay'
    assert lt_rep['holdings_as_of'] == target_d.isoformat()
    # On 2026-08-18: 10 SPY @ $110 = $1100, cash = $2000 -> AAPL lookthrough = $110!
    assert Decimal(lt_rep['valued_market_value']) == Decimal('1100')
    assert Decimal(lt_rep['cash']) == Decimal('2000')
    aapl_r = next(e for e in lt_rep['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl_r['lookthrough_value']) == Decimal('110')


# ---------------------------------------------------------------------------
# 3. Backfill Job Deduplication with Distinct `fetch_prices` & `allow_overwrite_invalidated_fine`
# ---------------------------------------------------------------------------

def test_batch3_backfill_dedup_isolates_fetch_prices_and_overwrite_fine(owner):
    """Same range with different fetch_prices or allow_overwrite_invalidated_fine MUST stay isolated; identical semantics dedup."""
    base = dict(currency='USD', date_from='2026-11-01', date_to='2026-11-10')
    d_from, d_to = date(2026, 11, 1), date(2026, 11, 10)
    prev_f0_o1 = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=d_from,
        date_to=d_to,
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    prev_f1_o1 = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=d_from,
        date_to=d_to,
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=True,
    )

    # All 4 combinations of (fetch_prices, allow_overwrite_invalidated_fine) MUST create 4 distinct jobs!
    j_f0_o0, d1 = jobs.enqueue_analytics_backfill_job(owner, **base, fetch_prices=False, allow_overwrite_invalidated_fine=False)
    j_f1_o0, d2 = jobs.enqueue_analytics_backfill_job(owner, **base, fetch_prices=True, allow_overwrite_invalidated_fine=False)
    j_f0_o1, d3 = jobs.enqueue_analytics_backfill_job(
        owner,
        **base,
        fetch_prices=False,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_f0_o1['input_version'],
        confirmed_target_evidence_version=prev_f0_o1['target_evidence_version'],
        confirmation_token=prev_f0_o1['confirmation_token'],
    )
    j_f1_o1, d4 = jobs.enqueue_analytics_backfill_job(
        owner,
        **base,
        fetch_prices=True,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_f1_o1['input_version'],
        confirmed_target_evidence_version=prev_f1_o1['target_evidence_version'],
        confirmation_token=prev_f1_o1['confirmation_token'],
    )

    assert (d1, d2, d3, d4) == (False, False, False, False)
    ids = {j_f0_o0.id, j_f1_o0.id, j_f0_o1.id, j_f1_o1.id}
    assert len(ids) == 4
    assert j_f0_o0.scope_payload['fetch_prices'] is False
    assert j_f1_o0.scope_payload['fetch_prices'] is True
    assert j_f0_o1.scope_payload['allow_overwrite_invalidated_fine'] is True and j_f0_o1.scope_payload['fetch_prices'] is False
    assert j_f1_o1.scope_payload['allow_overwrite_invalidated_fine'] is True and j_f1_o1.scope_payload['fetch_prices'] is True

    # Identical semantic requests MUST still deduplicate cleanly!
    rep_f0, dup_f0 = jobs.enqueue_analytics_backfill_job(owner, **base, fetch_prices=False, allow_overwrite_invalidated_fine=False)
    rep_f1, dup_f1 = jobs.enqueue_analytics_backfill_job(owner, **base, fetch_prices=True, allow_overwrite_invalidated_fine=False)
    rep_o1, dup_o1 = jobs.enqueue_analytics_backfill_job(
        owner,
        **base,
        fetch_prices=True,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_f1_o1['input_version'],
        confirmed_target_evidence_version=prev_f1_o1['target_evidence_version'],
        confirmation_token=prev_f1_o1['confirmation_token'],
    )
    assert dup_f0 is True and rep_f0.id == j_f0_o0.id
    assert dup_f1 is True and rep_f1.id == j_f1_o0.id
    assert dup_o1 is True and rep_o1.id == j_f1_o1.id

    # Mark cache-only (fetch_prices=False) job as succeeded on a brand-new range, then submit fetch_prices=True -> MUST NOT dedup onto succeeded cache-only job!
    base2 = dict(currency='USD', date_from='2026-10-01', date_to='2026-10-05')
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    r_cache = client.post(
        '/api/analytics/backfills',
        json={'currency': 'USD', 'from': '2026-10-01', 'to': '2026-10-05', 'fetch_prices': False},
    )
    assert r_cache.status_code == 202, r_cache.text
    cache_id = r_cache.json()['id']
    assert r_cache.json()['deduplicated'] is False

    with db.Session.begin() as s:
        row = s.get(db.ResearchJob, cache_id)
        row.status = 'succeeded'

    # Repeat cache-only -> dedups onto succeeded cache-only job
    r_cache_dup = client.post(
        '/api/analytics/backfills',
        json={'currency': 'USD', 'from': '2026-10-01', 'to': '2026-10-05', 'fetch_prices': False},
    )
    assert r_cache_dup.status_code == 202
    assert r_cache_dup.json()['deduplicated'] is True
    assert r_cache_dup.json()['id'] == cache_id

    # Now request fetch_prices=True on exact same range -> creates fresh job preserving fetch_prices=True!
    r_fetch = client.post(
        '/api/analytics/backfills',
        json={'currency': 'USD', 'from': '2026-10-01', 'to': '2026-10-05', 'fetch_prices': True},
    )
    assert r_fetch.status_code == 202
    assert r_fetch.json()['deduplicated'] is False
    assert r_fetch.json()['id'] != cache_id
    assert r_fetch.json()['scope']['fetch_prices'] is True


# ---------------------------------------------------------------------------
# 4. Fine Daily Settlement Closing `market_value`, Legacy Fallback & Strict Guards
# ---------------------------------------------------------------------------

def test_batch3_fine_settlement_stores_closing_market_value_for_same_day_buy(owner, monkeypatch):
    """compute_and_store_day must persist true closing market_value even when start_qty=0 (same-day buy)."""
    fixed_today = date(2026, 12, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)
    target_d = date(2026, 8, 18)

    with db.Session.begin() as s:
        acct_id = f'acct_fine_{uuid4().hex[:6]}'
        batch_id = f'batch_fine_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))
        s.add(
            db.Instrument(
                owner_id=owner,
                account_id=acct_id,
                symbol='SPY',
                currency='USD',
                asset_type='stock',
                market='US',
                provider_symbol='SPY',
                enabled=1,
            )
        )
        s.add(
            db.Batch(
                id=batch_id,
                owner_id=owner,
                account_id=acct_id,
                filename='fine_buy.csv',
                sha256=uuid4().hex,
                storage_key='fine_buy.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        # Opening cash $3000 on 2026-08-17, buy 10 SPY @ $100 ON target_d (2026-08-18) -> start_qty=0, end_qty=10
        for sid, dt, kind, sym, qty, px in [
            ('f-open', datetime(2026, 8, 17, 1, 0, tzinfo=timezone.utc), 'OPENING', 'USD', Decimal('3000'), Decimal('1')),
            ('f-buy', datetime(2026, 8, 18, 14, 0, tzinfo=timezone.utc), 'BUY', 'SPY', Decimal('10'), Decimal('100')),
        ]:
            s.add(
                db.Event(
                    id=str(uuid4()),
                    owner_id=owner,
                    account_id=acct_id,
                    batch_id=batch_id,
                    source_id=sid,
                    occurred_at=dt,
                    kind=kind,
                    symbol=sym,
                    currency='USD',
                    quantity=qty,
                    price=px,
                    fee=Decimal('0'),
                    fee_currency='USD',
                    active=1,
                    evidence={},
                )
            )

    # Run compute_and_store_day with deterministic intraday bars (prev close $100, end of day $110)
    day_prev_bj = datetime(2026, 8, 17, 23, 0, tzinfo=pnl_calendar.BJ_TZ)
    day_end_bj = datetime(2026, 8, 18, 23, 55, tzinfo=pnl_calendar.BJ_TZ)
    yahoo_cache = {'SPY': ([(day_prev_bj, Decimal('100')), (day_end_bj, Decimal('110'))], Decimal('100'))}
    with db.Session.begin() as s:
        tok = db.request_owner.set(owner)
        try:
            portfolio = main.snapshot(s, 'all')
            hv = pnl_calendar.build_holding_view(s, portfolio)
            hv['ledger_version'] = 1
            res = pnl_calendar.compute_and_store_day(
                s,
                owner=owner,
                target_day=target_d,
                holding_view=hv,
                manual_history={},
                yahoo_cache=yahoo_cache,
                currency_filter='USD',
                force=True,
            )
        finally:
            db.request_owner.reset(tok)

    usd_doc = res['USD']
    assert usd_doc['status'] == 'final'
    spy_entry = next(a for a in usd_doc['assets'] if a['symbol'] == 'SPY')
    assert Decimal(spy_entry['quantity']) == Decimal('0')
    assert Decimal(spy_entry['closing_quantity']) == Decimal('10')
    assert Decimal(spy_entry['market_value']) == Decimal('1100')

    # Historical look-through on 2026-08-18 reads SPY $1100 and cash $2000 (NOT $3100 cash!)
    # Also confirms static SPY snapshot (disclosed_at 2026-12-27T06:47:26Z) does NOT leak into 2026-08-18!
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    lt_doc = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': target_d.isoformat()}).json()
    assert lt_doc['historical_holdings_available'] is True
    assert lt_doc['holdings_source'] == 'daily_calendar'
    assert Decimal(lt_doc['valued_market_value']) == Decimal('1100')
    assert Decimal(lt_doc['cash']) == Decimal('2000')
    assert lt_doc['disclosures_used'] == []
    assert any(u['parent_symbol'] == 'SPY' and Decimal(u['undisclosed_value']) == Decimal('1100') for u in lt_doc['undisclosed_items'])


def test_batch3_lookthrough_rejects_legacy_missing_mv_conflicts_unsettled_in_transit_and_mismatch(owner, monkeypatch):
    """Legacy docs lacking market_value degrade/replay; conflicted, unsettled, in-transit, and mismatched docs are rejected."""
    fixed_today = date(2026, 12, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    cases = [
        # 1. Legacy fine doc missing market_value with opening quantity='0' (same-day buy) -> MUST NOT treat as cash!
        (
            '2026-09-01',
            {
                'closing_total': '3100',
                'closing_market_value': '1100',
                'cash_close': '2000',
                'assets': [{'asset_key': 'stock:US:USD:SPY', 'symbol': 'SPY', 'quantity': '0', 'status': 'ok'}],
            },
            'missing_historical_valuation',
        ),
        # 2. Cash conflict -> hard reject
        (
            '2026-09-02',
            {
                'closing_total': '1000',
                'cash_conflict': True,
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'cash_conflict',
        ),
        # 3. Unsettled / provisional -> hard reject
        (
            '2026-09-03',
            {
                'closing_total': '1000',
                'is_provisional': True,
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'unsettled_historical_snapshot',
        ),
        # 4. Settlement not allowed -> hard reject
        (
            '2026-09-04',
            {
                'closing_total': '1000',
                'settlement_allowed': False,
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'settlement_not_allowed',
        ),
        # 5. Unsettled in-transit balance -> MUST NOT be folded into cash!
        (
            '2026-09-05',
            {
                'closing_total': '2500',
                'closing_market_value': '1000',
                'cash_close': '1000',
                'in_transit_close': '500',
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'in_transit_unsettled',
        ),
        # 6. Summary mismatch (asset market_value sum != closing_market_value) -> hard reject
        (
            '2026-09-06',
            {
                'closing_total': '2000',
                'closing_market_value': '1500',
                'cash_close': '500',
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'summary_mismatch',
        ),
        # 7. Unsupported schema (e.g. schema=99) -> rejected as stale/untrusted version
        (
            '2026-09-07',
            {
                'schema': 99,
                'closing_total': '1000',
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'stale_historical_snapshot',
        ),
        # 8. Non-integer / string / bool calculation_version & ledger_version -> rejected safely without int() crash
        (
            '2026-09-08',
            {
                'calculation_version': '2',
                'closing_total': '1000',
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'stale_historical_snapshot',
        ),
        (
            '2026-09-09',
            {
                'ledger_version': True,
                'calculation_version': 'bad_ver',
                'closing_total': '1000',
                'assets': [{'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'market_value': '1000', 'status': 'ok'}],
            },
            'stale_historical_snapshot',
        ),
    ]

    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        for day_iso, overrides, _expected_reason in cases:
            doc = {
                'schema': 3,
                'granularity': 'fine',
                'currency': 'USD',
                'date': day_iso,
                'timezone': 'Asia/Shanghai',
                'status': 'final',
                'calculation_version': 2,
                'ledger_version': 1,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': overrides['closing_total'],
                'net_flow': '0',
                'net_pnl': '0',
                'pnl': '0',
                'unattributed_pnl': '0',
                **overrides,
            }
            s.add(db.Setting(key=pnl_calendar.day_setting_key(owner, 'USD', day_iso), value=doc))

    for day_iso, _overrides, expected_reason in cases:
        resp = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': day_iso}).json()
        assert resp['status'] == 'unavailable', f'{day_iso}: expected unavailable, got {resp}'
        assert resp['historical_holdings_available'] is False
        assert resp['historical_holdings_reason'] == expected_reason
        assert resp['exposures'] == []
        assert Decimal(resp['cash']) == Decimal('0')

    # Future report_date > disclosed_at (BJ date) MUST be rejected on import (422),
    # and even a pre-existing anomalous DB row with report_date > as_of MUST remain invisible!
    r_bad_rd = client.post(
        '/api/analytics/constituents/import',
        json={
            'items': [
                {
                    'parent_key': 'etf:US:USD:ANOMETF',
                    'child_key': 'stock:US:USD:AAPL',
                    'child_symbol': 'AAPL',
                    'weight': '0.25',
                    'report_date': '2026-10-31',
                    'disclosed_at': '2026-10-01T00:00:00Z',
                }
            ],
            'source': 'bad_report_date',
        },
    )
    assert r_bad_rd.status_code == 422

    with db.Session.begin() as s:
        s.add(
            db.InstrumentConstituent(
                scope='private',
                owner_id=owner,
                parent_key='etf:US:USD:ANOMETF',
                child_key='stock:US:USD:AAPL',
                child_symbol='AAPL',
                child_name='Apple Inc.',
                weight=Decimal('0.25'),
                report_date=date(2026, 10, 31),
                disclosed_at=datetime(2026, 9, 15, 0, 0, tzinfo=timezone.utc),
                source='legacy_anomalous_row',
                version=1,
                payload={},
            )
        )
        _seed_daily_calendar_snapshot(
            s,
            owner,
            'USD',
            '2026-10-10',
            closing_total='1000',
            assets=[
                {'asset_key': 'etf:US:USD:ANOMETF', 'symbol': 'ANOMETF', 'asset_type': 'etf', 'market': 'US', 'market_value': '1000', 'status': 'ok'},
            ],
            ledger_version=1,
        )
    lt_anom = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-10-10'}).json()
    assert lt_anom['disclosures_used'] == []
    assert any(u['parent_symbol'] == 'ANOMETF' and Decimal(u['undisclosed_weight']) == Decimal('1') for u in lt_anom['undisclosed_items'])


# ---------------------------------------------------------------------------
# 5. H5/A2 Research Job Final Status Semantics (partial / failed vs succeeded & dedup)
# ---------------------------------------------------------------------------

def test_batch3_backfill_job_reports_failed_or_partial_and_never_dedups_incomplete_runs(owner):
    """Unrecoverable openings, unauthorized invalidated fine skips, and cash conflicts must report failed/partial, never succeeded."""
    # 5a. No verifiable opening anchor -> failed (unrecoverable_opening) & NOT deduplicated on retry
    j_unrec, dup0 = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-07-01',
        date_to='2026-07-03',
        fetch_prices=False,
    )
    assert dup0 is False
    assert jobs.run_research_job_once(job_id_filter=j_unrec.id) is True
    done_unrec = jobs.get_research_job(owner, j_unrec.id)
    assert done_unrec is not None
    assert done_unrec.status == 'failed'
    assert done_unrec.error_code == 'unrecoverable_opening'
    assert int(done_unrec.result_summary.get('unrecoverable_days') or 0) == 3

    j_unrec2, dup_unrec2 = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-07-01',
        date_to='2026-07-03',
        fetch_prices=False,
    )
    assert dup_unrec2 is False
    assert j_unrec2.id != j_unrec.id

    # Seed opening cash $1000 on 2026-08-01 at ledger_version=2, plus invalidated fine settlements (lv=1) on 08-01 & 08-02
    with db.Session.begin() as s:
        acct_id = f'acct_job_{uuid4().hex[:6]}'
        batch_id = f'batch_job_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))
        s.add(
            db.Instrument(
                owner_id=owner,
                account_id=acct_id,
                symbol='SPY',
                currency='USD',
                asset_type='stock',
                market='US',
                provider_symbol='SPY',
                enabled=1,
            )
        )
        s.add(
            db.Batch(
                id=batch_id,
                owner_id=owner,
                account_id=acct_id,
                filename='job_status.csv',
                sha256=uuid4().hex,
                storage_key='job_status.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 2}))
        s.add(
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='job-open-cash',
                occurred_at=datetime(2026, 8, 1, 1, 0, tzinfo=timezone.utc),
                kind='OPENING',
                symbol='USD',
                currency='USD',
                quantity=Decimal('1000'),
                price=Decimal('1'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={},
            )
        )
        for day_iso in ('2026-08-01', '2026-08-02'):
            s.add(
                db.Setting(
                    key=pnl_calendar.day_setting_key(owner, 'USD', day_iso),
                    value={
                        'schema': 3,
                        'date': day_iso,
                        'currency': 'USD',
                        'timezone': 'Asia/Shanghai',
                        'status': 'final',
                        'calculation_version': 2,
                        'ledger_version': 1,  # stale relative to ledger_version=2!
                        'is_estimated': False,
                        'is_provisional': False,
                        'missing_count': 0,
                        'cash_conflict': False,
                        'settlement_allowed': True,
                        'opening_total': '1000',
                        'closing_total': '1000',
                        'net_flow': '0',
                        'net_pnl': '0',
                        'pnl': '0',
                        'unattributed_pnl': '0',
                        'assets': [],
                    },
                )
            )

    # 5b. Range containing ONLY unauthorized invalidated fine days -> failed (needs_explicit_recalc), NOT succeeded/deduped
    j_skip_only, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-02',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
    )
    assert jobs.run_research_job_once(job_id_filter=j_skip_only.id) is True
    done_skip_only = jobs.get_research_job(owner, j_skip_only.id)
    assert done_skip_only is not None
    assert done_skip_only.status == 'failed'
    assert done_skip_only.error_code == 'needs_explicit_recalc'
    assert int(done_skip_only.result_summary.get('needs_explicit_recalc') or 0) == 2

    j_skip_retry, dup_skip_retry = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-02',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
    )
    assert dup_skip_retry is False
    assert j_skip_retry.id != j_skip_only.id

    # 5c. Range mixing unauthorized invalidated fine days (08-01..02) + clean day (08-03) -> partial (needs_explicit_recalc)
    j_partial, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-03',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=False,
    )
    assert jobs.run_research_job_once(job_id_filter=j_partial.id) is True
    done_partial = jobs.get_research_job(owner, j_partial.id)
    assert done_partial is not None
    assert done_partial.status == 'partial'
    assert done_partial.error_code == 'needs_explicit_recalc'
    assert int(done_partial.result_summary.get('written_clean_days') or 0) == 1
    assert int(done_partial.result_summary.get('needs_explicit_recalc') or 0) == 2

    # 5d. Authorized overwrite (allow_overwrite_invalidated_fine=True) with real trial confirmation succeeds completely;
    #     after overwrite mutates target docs, old credentials MUST 409, and re-trialing deduplicates cleanly on identical new evidence!
    prev_auth = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 3),
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    j_auth, dup_auth = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-03',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_auth['input_version'],
        confirmed_target_evidence_version=prev_auth['target_evidence_version'],
        confirmation_token=prev_auth['confirmation_token'],
    )
    assert dup_auth is False
    # Same-evidence duplicate before execution deduplicates cleanly onto active j_auth!
    j_auth_active_dup, dup_active = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-03',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_auth['input_version'],
        confirmed_target_evidence_version=prev_auth['target_evidence_version'],
        confirmation_token=prev_auth['confirmation_token'],
    )
    assert dup_active is True
    assert j_auth_active_dup.id == j_auth.id

    assert jobs.run_research_job_once(job_id_filter=j_auth.id) is True
    done_auth = jobs.get_research_job(owner, j_auth.id)
    assert done_auth is not None
    assert done_auth.status == 'succeeded'
    assert done_auth.error_code is None

    # Old confirmation credentials are now stale after target docs were overwritten -> MUST raise 409!
    with pytest.raises(HTTPException) as exc_stale:
        jobs.enqueue_analytics_backfill_job(
            owner,
            currency='USD',
            date_from='2026-08-01',
            date_to='2026-08-03',
            fetch_prices=False,
            allow_overwrite_invalidated_fine=True,
            confirmed_input_version=prev_auth['input_version'],
            confirmed_target_evidence_version=prev_auth['target_evidence_version'],
            confirmation_token=prev_auth['confirmation_token'],
        )
    assert exc_stale.value.status_code == 409

    # Re-trial on post-overwrite evidence -> matches succeeded j_auth's post-completion cursor digest and reuses j_auth!
    prev_post = bf.preview_backfill(
        owner,
        currency='USD',
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 3),
        include_trial=True,
        allow_overwrite_invalidated_fine=True,
        fetch_prices=False,
    )
    assert prev_post['target_evidence_version'] != prev_auth['target_evidence_version']
    assert done_auth.cursor.get('expected_target_evidence_version') == prev_post['target_evidence_version']
    j_post, dup_post = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-01',
        date_to='2026-08-03',
        fetch_prices=False,
        allow_overwrite_invalidated_fine=True,
        confirmed_input_version=prev_post['input_version'],
        confirmed_target_evidence_version=prev_post['target_evidence_version'],
        confirmation_token=prev_post['confirmation_token'],
    )
    assert dup_post is True
    assert j_post.id == j_auth.id

    # 5e. Cash conflict (withdrawal exceeding cash balance -> negative cash) -> failed (cash_conflict), NOT succeeded/deduped
    with db.Session.begin() as s:
        s.add(
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='job-over-withdraw',
                occurred_at=datetime(2026, 8, 5, 2, 0, tzinfo=timezone.utc),
                kind='WITHDRAWAL',
                symbol='USD',
                currency='USD',
                quantity=Decimal('2500'),
                price=Decimal('1'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={},
            )
        )
        s.get(db.Setting, f'ledger:{owner}').value = {'n': 3}

    j_conf, _ = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-05',
        date_to='2026-08-05',
        fetch_prices=False,
    )
    assert jobs.run_research_job_once(job_id_filter=j_conf.id) is True
    done_conf = jobs.get_research_job(owner, j_conf.id)
    assert done_conf is not None
    assert done_conf.status == 'failed'
    assert done_conf.error_code == 'cash_conflict'
    assert int(done_conf.result_summary.get('conflict_days') or 0) == 1

    j_conf2, dup_conf2 = jobs.enqueue_analytics_backfill_job(
        owner,
        currency='USD',
        date_from='2026-08-05',
        date_to='2026-08-05',
        fetch_prices=False,
    )
    assert dup_conf2 is False
    assert j_conf2.id != j_conf.id


# ---------------------------------------------------------------------------
# 6. A2 Manual Unanchored Missing Price (No Fake Zero) & Closed-Day Carry Guard
# ---------------------------------------------------------------------------

def test_batch3_a2_manual_snapshot_without_price_preserves_missing_asset_no_fake_zero(owner):
    """A manual holding with value>0 and quantity=None lacking price on snapshot day MUST stay missing (never fake zero)."""
    from app.analytics import backfill as bf

    with db.Session.begin() as s:
        acct_id = f'acct_m_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_id, owner_id=owner, name='支付宝 CNY', platform='支付宝', currency='CNY'))
        s.add(
            db.ManualSnapshot(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                symbol='007466',
                value=Decimal('10000'),
                quantity=None,
                profit_kind='unspecified',
                asset_type='fund',
                market='FUND_CN',
                market_symbol='007466',
                note='',
                source_choice='manual',
                archived=False,
                as_of=datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
            )
        )

    with db.Session() as s:
        rep = bf.replay_daily_close_range(
            s,
            owner,
            'CNY',
            date(2026, 12, 20),
            date(2026, 12, 21),
            include_fx_check=False,
        )

    for day_iso in ('2026-12-20', '2026-12-21'):
        doc = rep['docs_by_day'][day_iso]
        assert doc['status'] == 'missing', f'{day_iso}: expected missing, got {doc}'
        assert doc['closing_total'] is None
        assert doc['net_pnl'] is None
        assert doc['missing_count'] == 1
        assert len(doc['assets']) == 1
        assert doc['assets'][0]['symbol'] == '007466'
        assert doc['assets'][0]['status'] == 'missing'
        assert doc['assets'][0]['market_value'] is None


def test_batch3_a2_resolve_price_for_day_never_carries_across_missing_trading_day():
    """Closed weekend/holiday MUST NOT carry forward a Thursday close across a missing Friday trading day."""
    thu = date(2026, 11, 5)
    fri = date(2026, 11, 6)
    sat = date(2026, 11, 7)

    thu_bar = db.HistoricalPriceBar(
        market='US',
        symbol='SPY',
        trading_date=thu,
        business_date_bj=thu,
        price_basis='unadjusted_close',
        source='yahoo',
        version=1,
        close_price=Decimal('100'),
        currency='USD',
        is_official=True,
        is_estimated=False,
    )
    res_missing = pe.resolve_price_for_day({thu: thu_bar}, 'US', sat)
    assert res_missing.status == 'missing'
    assert res_missing.price is None

    fri_bar = db.HistoricalPriceBar(
        market='US',
        symbol='SPY',
        trading_date=fri,
        business_date_bj=fri,
        price_basis='unadjusted_close',
        source='yahoo',
        version=1,
        close_price=Decimal('105'),
        currency='USD',
        is_official=True,
        is_estimated=False,
    )
    res_ok = pe.resolve_price_for_day({thu: thu_bar, fri: fri_bar}, 'US', sat)
    assert res_ok.status == 'closed'
    assert res_ok.price == Decimal('105')
    assert res_ok.carried_from_date == fri


# ---------------------------------------------------------------------------
# 7. A3 Missing Ledger Components & Review Evidence Integrity (Flat Week / Gaps)
# ---------------------------------------------------------------------------

def test_batch3_a3_missing_ledger_components_and_review_evidence_integrity(owner):
    """Missing ledger_components leaves cash_contribution/other_fees None & blocks ranking; review evidence_ids never dangle."""
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        # 7a. 3 reconciled days where day 2 omits ledger_components
        for day_iso, open_t, close_t, net, has_comps in [
            ('2026-11-02', '1000', '1010', '10', True),
            ('2026-11-03', '1010', '1010', '0', False),
            ('2026-11-04', '1010', '1020', '10', True),
        ]:
            doc = {
                'schema': 3,
                'currency': 'USD',
                'date': day_iso,
                'timezone': 'Asia/Shanghai',
                'status': 'final',
                'calculation_version': 2,
                'ledger_version': 1,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': open_t,
                'closing_total': close_t,
                'net_flow': '0',
                'net_pnl': net,
                'pnl': net,
                'unattributed_pnl': '0',
                'assets': [{'asset_key': 'stock:US:USD:SPY', 'symbol': 'SPY', 'market': 'US', 'status': 'ok', 'pnl': net}],
            }
            if has_comps:
                doc['ledger_components'] = {
                    'trade_fees': '0',
                    'dividends': '0',
                    'standalone_fees': '0',
                    'withholding_tax': '0',
                    'opening_cash': '0',
                }
            s.add(db.Setting(key=pnl_calendar.day_setting_key(owner, 'USD', day_iso), value=doc))

        # 7b. Flat 7-day week (all zero PnL)
        for day_num in range(9, 16):
            day_iso = f'2026-11-{day_num:02d}'
            s.add(
                db.Setting(
                    key=pnl_calendar.day_setting_key(owner, 'USD', day_iso),
                    value={
                        'schema': 3,
                        'currency': 'USD',
                        'date': day_iso,
                        'timezone': 'Asia/Shanghai',
                        'status': 'final',
                        'calculation_version': 2,
                        'ledger_version': 1,
                        'is_estimated': False,
                        'is_provisional': False,
                        'missing_count': 0,
                        'cash_conflict': False,
                        'settlement_allowed': True,
                        'opening_total': '1000',
                        'closing_total': '1000',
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
                        'assets': [{'asset_key': 'stock:US:USD:SPY', 'symbol': 'SPY', 'market': 'US', 'status': 'ok', 'pnl': '0'}],
                    },
                )
            )

    attr = client.get(
        '/api/analytics/attribution',
        params={'from': '2026-11-02', 'to': '2026-11-04', 'currency': 'USD'},
    ).json()
    assert Decimal(attr['data']['net_pnl']) == Decimal('20')
    assert attr['data']['cash_contribution'] is None
    assert attr['data']['other_fees'] is None
    assert attr['data']['ranking_reliable'] is False
    assert '分项' in (attr['data']['ranking_blocked_reason'] or '')

    # Flat week review: zero-PnL best/worst day evidence_ids MUST resolve in evidence_refs!
    rev_flat = client.get(
        '/api/analytics/review',
        params={'from': '2026-11-09', 'to': '2026-11-15', 'currency': 'USD', 'granularity': 'week'},
    ).json()
    flat_ref_ids = {r['id'] for r in rev_flat['evidence_refs']}
    assert any(c['id'] == 'rev:best_worst_days' for c in rev_flat['data']['conclusions'])
    for c in rev_flat['data']['conclusions']:
        for eid in c['evidence_ids']:
            assert eid in flat_ref_ids, f'Dangling evidence_id {eid} in flat-week conclusion {c["id"]}'

    # Gap week review (drop 2026-11-12): rev:operations_fees MUST NOT reference dangling recon_id!
    with db.Session.begin() as s:
        row = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-12'))
        s.delete(row)

    rev_gap = client.get(
        '/api/analytics/review',
        params={'from': '2026-11-09', 'to': '2026-11-15', 'currency': 'USD', 'granularity': 'week'},
    ).json()
    gap_ref_ids = {r['id'] for r in rev_gap['evidence_refs']}
    assert any(c['id'] == 'rev:operations_fees' for c in rev_gap['data']['conclusions'])
    for c in rev_gap['data']['conclusions']:
        for eid in c['evidence_ids']:
            assert eid in gap_ref_ids, f'Dangling evidence_id {eid} in gap-week conclusion {c["id"]}'
