"""Synthetic P0a acceptance tests (A1-A4) for NewsDesk local routing, parity, isolation, and archives."""
from datetime import datetime, timezone
from decimal import Decimal
import urllib.request
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import main as main_mod
from app import market as market_mod
from app import news_desk
from app.db import Account, Instrument, SavedReport, Session, Setting, request_owner
from test_api import client, isolated_uploads, upload
from test_domain import deposit, row

FORBIDDEN_VALUATION_KEYS = {
    'value',
    'known_value',
    'weight',
    'cost',
    'profit',
    'holding_pnl',
    'cash',
    'valued_market_value',
    'total_with_cash',
    'quantity',
    'price',
}


def holding(**fields):
    return {
        'account_id': None,
        'currency': 'USD',
        'symbol': 'AAPL',
        'value': '1000',
        'as_of': '2026-10-23T13:00:00+08:00',
        **fields,
    }


def batch(c, *items, request_id=None):
    return c.post('/api/manual-holdings/batch', json={
        'request_id': request_id or str(uuid4()),
        'items': list(items),
    })


def _assert_no_valuation_keys(obj):
    if isinstance(obj, dict):
        overlap = FORBIDDEN_VALUATION_KEYS & set(obj.keys())
        assert not overlap, f'Valuation keys must not appear in /api/news/overview: {overlap}'
        for val in obj.values():
            _assert_no_valuation_keys(val)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_valuation_keys(item)


def test_a1_key_parity_all_holding_states_cash_only_and_empty(client):
    c = client

    # 1. Completely empty portfolio
    empty_ov = c.get('/api/news/overview')
    assert empty_ov.status_code == 200
    empty_data = empty_ov.json()
    assert empty_data['currencies'] == []
    assert empty_data['assets_by_key'] == {}
    assert empty_data['auto_refresh_enabled'] is False
    _assert_no_valuation_keys(empty_data)

    # 2. Cash-only currency (EUR deposit with no buys)
    eur_acc = c.post('/api/accounts', json={'name': 'Euro Cash', 'platform': 'Other', 'currency': 'EUR'}).json()['id']
    eur_bid = c.post(
        f'/api/import/{eur_acc}',
        files={
            'file': (
                'eur.csv',
                'source_id,occurred_at,kind,symbol,currency,quantity,price,fee,fee_currency\n'
                'eur-dep-1,2026-10-10T10:00:00+08:00,DEPOSIT,EUR,EUR,500,1,0,EUR\n',
                'text/csv',
            )
        },
    ).json()['id']
    from app.worker import run_once
    run_once()
    assert c.post(f'/api/batches/{eur_bid}/commit', json={'version': 1}).status_code == 200

    # 3. Ledger holdings on USD 'test': AAPL (multi-source same key), OVER (manual override), EXCL (excluded)
    bid = upload(c, [
        deposit('5000'),
        row(id='buy-aapl', symbol='AAPL', q='2', p='150'),
        row(id='buy-over', symbol='OVER', q='1', p='100'),
        row(id='buy-excl', symbol='EXCL', q='1', p='80'),
    ])
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert c.post('/api/quotes', json={
        'symbol': 'AAPL', 'currency': 'USD', 'price': '160',
        'as_of': '2026-10-23T12:00:00+08:00', 'source': 'QA',
    }).status_code == 200
    assert c.post('/api/quotes', json={
        'symbol': 'OVER', 'currency': 'USD', 'price': '110',
        'as_of': '2026-10-23T12:00:00+08:00', 'source': 'QA',
    }).status_code == 200
    with Session.begin() as s:
        s.add(Instrument(
            account_id='test', symbol='AAPL', currency='USD',
            asset_type='stock', market='US', provider_symbol='AAPL', enabled=0,
        ))
        s.add(Instrument(
            account_id='test', symbol='OVER', currency='USD',
            asset_type='stock', market='US', provider_symbol='OVER', enabled=0,
        ))

    # Exclude ledger EXCL
    assert c.post('/api/ledger-holdings/exclude', json={
        'account_id': 'test', 'symbol': 'EXCL', 'excluded': True,
    }).status_code == 200

    # Add manual override on OVER, multi-source manual AAPL, source-free CN stock, new unclassified code, and to-be-archived row
    assert batch(
        c,
        holding(account_id='test', currency='USD', symbol='OVER', value='130', asset_type='stock', market='US', source_choice='manual'),
        holding(account_id=None, currency='USD', symbol='AAPL', value='480', asset_type='stock', market='US'),
        holding(account_id=None, currency='CNY', symbol='600519', value='4000', asset_type='stock', market='CN_SH'),
        holding(account_id=None, currency='USD', symbol='MYNEW99', value='250', asset_type='other', market=''),
        holding(account_id=None, currency='USD', symbol='ARCHIVED_SYM', value='300', asset_type='stock', market='US'),
    ).status_code == 200

    # Archive ARCHIVED_SYM
    hv = c.get('/api/dashboard/all').json()['holding_view']
    arch_item = next(m for m in hv['manual_items'] if m['symbol'] == 'ARCHIVED_SYM')
    assert batch(
        c,
        holding(
            account_id=arch_item['account_id'],
            currency='USD',
            symbol='ARCHIVED_SYM',
            value='300',
            asset_type='stock',
            market='US',
            expected_id=arch_item['id'],
            archived=True,
        ),
    ).status_code == 200

    dash = c.get('/api/dashboard/all').json()
    insights = dash['portfolio_insights']
    ov = c.get('/api/news/overview').json()
    _assert_no_valuation_keys(ov)

    # Exact currency and asset-key set parity with portfolio_insights
    ins_by_cur = {cur['currency']: cur for cur in insights['currencies']}
    ov_by_cur = {cur['currency']: cur for cur in ov['currencies']}
    assert set(ov_by_cur.keys()) == set(ins_by_cur.keys()) == {'CNY', 'EUR', 'USD'}

    for cur_code, ins_cur in ins_by_cur.items():
        ov_cur = ov_by_cur[cur_code]
        ins_keys = [a['key'] for a in ins_cur['assets']]
        ov_keys = ov_cur['asset_keys']
        assert len(ov_keys) == len(set(ov_keys))
        assert set(ov_keys) == set(ins_keys)
        assert ov_cur['coverage']['effective_asset_count'] == len(ins_keys)

    # Cash-only EUR creates zero security entries
    eur_ov = ov_by_cur['EUR']
    assert eur_ov['asset_keys'] == []
    assert eur_ov['coverage'] == {
        'effective_asset_count': 0,
        'confirmed_identity_count': 0,
        'with_research_link_count': 0,
        'refreshable_count': 0,
    }
    assert all(item['currency'] != 'EUR' for item in ov['assets_by_key'].values())

    # Excluded ledger & archived holdings do not appear; multi-source AAPL appears once
    usd_keys = ov_by_cur['USD']['asset_keys']
    assert usd_keys.count('stock:US:USD:AAPL') == 1
    assert 'stock:US:USD:OVER' in usd_keys
    assert not any('EXCL' in k or 'ARCHIVED_SYM' in k for k in usd_keys)

    # Unclassified new code appears with explicit gap reason and zero fabricated URLs
    new_key = next(k for k in usd_keys if 'MYNEW99' in k)
    new_info = ov['assets_by_key'][new_key]
    assert new_info['has_research_entry'] is False
    assert new_info['research_entries'] == []
    assert new_info['gap_kind'] == 'unclassified_or_missing_market'
    assert new_info['gap_reason']


def test_a1_generic_source_routing_markets_types_derivatives_and_market_links(client):
    c = client
    assert batch(
        c,
        holding(currency='USD', symbol='AMZN', value='1000', asset_type='stock', market='US'),
        holding(currency='USD', symbol='QQQM', value='800', asset_type='etf', market='US'),
        holding(currency='CNY', symbol='600519', value='4000', asset_type='stock', market='CN_SH'),
        holding(currency='CNY', symbol='510300', value='3500', asset_type='etf', market='CN_SH'),
        holding(currency='CNY', symbol='000001', value='2000', asset_type='stock', market='CN_SZ'),
        holding(currency='CNY', symbol='000001', value='2500', asset_type='fund', market='FUND_CN'),
        holding(currency='HKD', symbol='0700', value='1200', asset_type='stock', market='HK'),
        holding(currency='USDT', symbol='SOL', value='500', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT'),
        holding(currency='USDT', symbol='SOL-USDT-SWAP', value='250', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT-SWAP'),
        holding(currency='USD', symbol='NVDAX', value='300', asset_type='crypto', market='CRYPTO', market_symbol='NVDAX', note='股票代币'),
        holding(currency='USDT', symbol='MYTOKEN', value='150', asset_type='crypto', market='CRYPTO'),
        holding(currency='JPY', symbol='7203', value='90000', asset_type='stock', market='JP'),
    ).status_code == 200

    # Bind existing market_url on AMZN and on unverified MYTOKEN
    hv = c.get('/api/dashboard/all').json()['holding_view']
    amzn_pos = next(p for p in hv['positions'] if p['symbol'] == 'AMZN')
    tok_pos = next(p for p in hv['positions'] if p['symbol'] == 'MYTOKEN')
    assert c.put('/api/holding-links', json={
        'account_id': amzn_pos['account_id'],
        'symbol': 'AMZN',
        'url': 'https://finance.yahoo.com/quote/AMZN',
    }).status_code == 200
    assert c.put('/api/holding-links', json={
        'account_id': tok_pos['account_id'],
        'symbol': 'MYTOKEN',
        'url': 'https://example.com/mytoken',
    }).status_code == 200

    ov = c.get('/api/news/overview').json()
    by_key = ov['assets_by_key']

    # US stock vs US ETF share stock:US:USD prefix, routed by asset_type not key prefix
    amzn = by_key['stock:US:USD:AMZN']
    qqqm = by_key['stock:US:USD:QQQM']
    assert amzn['asset_type'] == 'stock' and amzn['has_research_entry'] is True
    assert amzn['research_entries'][0]['entry_level'] == 'search_portal'
    assert amzn['research_entries'][0]['copy_code'] == 'AMZN'
    assert len(amzn['market_links']) == 1
    assert amzn['market_links'][0]['tier_label'] == '行情链接'
    assert amzn['market_links'][0]['auto_subscribe'] is False

    assert qqqm['asset_type'] == 'etf' and qqqm['has_research_entry'] is True
    assert all(e['entry_level'] == 'entity_search_portal' for e in qqqm['research_entries'])
    assert qqqm['research_entries'][0]['copy_code'] == 'QQQM'

    # CN stock 000001 and CN fund 000001 remain completely separate with leading zeros preserved
    sz_stock = by_key['stock:CN_SZ:CNY:000001.SZ']
    cn_fund = by_key['fund:FUND_CN:CNY:000001']
    assert sz_stock['asset_type'] == 'stock'
    assert any(e['institution'] == '深圳证券交易所' and e['copy_code'] == '000001' for e in sz_stock['research_entries'])
    assert cn_fund['asset_type'] == 'fund'
    csrc_entry = next(e for e in cn_fund['research_entries'] if e['entry_tier'] == 'regulatory')
    aux_entry = next(e for e in cn_fund['research_entries'] if e['entry_tier'] == 'third_party')
    assert csrc_entry['copy_code'] == '000001' and csrc_entry['search_hint']
    # Direct auxiliary page is NOT a search portal -> no copy_code/search_hint
    assert aux_entry['url'] == 'https://fund.eastmoney.com/000001.html'
    assert aux_entry['copy_code'] is None and aux_entry['search_hint'] is None

    # HK stock converts to 5-digit HKEXnews code separately from provider code
    hk = by_key['stock:HK:HKD:0700.HK']
    assert hk['target_codes']['hkex_code'] == '00700'
    assert hk['target_codes']['provider_code'] == '0700.HK'
    assert hk['research_entries'][0]['copy_code'] == '00700'

    # Crypto spot gets verified directory; derivative, stock token, and unknown token NEVER inherit spot
    sol_spot = by_key['crypto:CRYPTO:USDT:SOL']
    assert sol_spot['has_research_entry'] is True
    assert all(e['entry_tier'] == 'issuer' and e['copy_code'] is None for e in sol_spot['research_entries'])

    swap = next(v for v in by_key.values() if v['symbol'] == 'SOL-USDT-SWAP')
    assert swap['is_derivative'] is True
    assert swap['has_research_entry'] is False
    assert swap['research_entries'] == []
    assert swap['gap_kind'] == 'derivative_no_spot_inheritance'

    stock_tok = next(v for v in by_key.values() if v['symbol'] == 'NVDAX')
    assert stock_tok['crypto_tag'] == 'stock_token'
    assert stock_tok['has_research_entry'] is False
    assert stock_tok['research_entries'] == []
    assert stock_tok['gap_kind'] == 'stock_token_no_spot_inheritance'

    unknown_tok = next(v for v in by_key.values() if v['symbol'] == 'MYTOKEN')
    assert unknown_tok['has_research_entry'] is False
    assert unknown_tok['research_entries'] == []
    assert unknown_tok['gap_kind'] == 'unverified_crypto_project'
    assert len(unknown_tok['market_links']) == 1 and unknown_tok['market_links'][0]['tier_label'] == '行情链接'

    # Unconfigured market (JP) shows explicit gap and fabricates zero URLs
    jp = by_key['stock:JP:JPY:7203.T']
    assert jp['has_research_entry'] is False
    assert jp['research_entries'] == []
    assert jp['gap_kind'] == 'unconfigured_market_template'

    # Every emitted link across all assets is public HTTPS, manual_verify, not auto-fetched
    for item in by_key.values():
        assert item['refresh_status'] == 'no_subscription'
        assert item['refreshable'] is False
        for entry in item['research_entries'] + item['market_links']:
            assert entry['url'].startswith('https://')
            assert entry['access_mode'] == 'manual_verify'
            assert entry['auto_fetched'] is False
            assert entry['auto_subscribe'] is False


def test_a2_60_40_missing_cash_zero_denom_partial_mixed_as_of_and_boundaries(client):
    c = client

    # 1. Exact verification example: USD 60 / 40 / missing-price + cash 50
    bid = upload(c, [
        deposit('150'),
        row(id='buy-miss', symbol='MISS', q='1', p='100'),
    ])
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert batch(
        c,
        holding(currency='USD', symbol='ALPHA', value='60', cost='50', asset_type='stock', market='US', as_of='2026-10-20T12:00:00+08:00'),
        holding(currency='USD', symbol='BETA', value='40', cost='45', asset_type='stock', market='US', as_of='2026-10-23T12:00:00+08:00'),
        # Separate HKD currency with zero denominator
        holding(currency='HKD', symbol='ZERO', value='0', cost='100', asset_type='stock', market='HK'),
        # Separate CNY currency hitting exact 50% and 30% boundaries + >3 valued assets (use_top3=True)
        holding(currency='CNY', symbol='600519', value='50', cost='40', asset_type='stock', market='CN_SH'),
        holding(currency='CNY', symbol='510300', value='30', cost='25', asset_type='etf', market='CN_SH'),
        holding(currency='CNY', symbol='000001', value='15', cost='10', asset_type='fund', market='FUND_CN'),
        holding(currency='CNY', symbol='601318', value='5', cost='5', asset_type='stock', market='CN_SH'),
    ).status_code == 200

    # Inject one failed reference quote status for ALPHA; leave BETA unverified (must NOT count as failed)
    with Session.begin() as s:
        s.add(Setting(
            key='manual_quote_status',
            value={'items': {'stock:US:USD:ALPHA': {'error': 'synthetic verify error', 'checked_at': '2026-10-23T12:00:00+00:00'}}},
        ))

    dash = c.get('/api/dashboard/all').json()
    ins_by_cur = {cur['currency']: cur for cur in dash['portfolio_insights']['currencies']}
    ov_by_cur = {cur['currency']: cur for cur in c.get('/api/news/overview').json()['currencies']}

    usd = ins_by_cur['USD']
    assert Decimal(usd['cash']) == Decimal('50')
    assert Decimal(usd['valued_market_value']) == Decimal('100')
    assert usd['complete_valuation'] is False
    assert usd['missing_value_rows'] == 1
    assert usd['mixed_as_of'] is True
    assert [a['symbol'] for a in usd['assets']] == ['ALPHA', 'BETA', 'MISS']
    # As in test_portfolio_insights, weights include positive cash, excluding unpriced holdings.
    assert Decimal(usd['total_with_cash']) == Decimal('150')
    assert Decimal(usd['assets'][0]['weight']) == Decimal('60') / Decimal('150')
    assert abs(Decimal(usd['assets'][1]['weight']) - Decimal('40') / Decimal('150')) < Decimal('1e-18')
    assert abs(Decimal(usd['cash_weight']) - Decimal('50') / Decimal('150')) < Decimal('1e-18')
    assert usd['assets'][2]['weight'] is None
    assert usd['concentration']['use_top3'] is False
    assert usd['concentration']['largest']['symbol'] == 'ALPHA'
    assert Decimal(usd['concentration']['largest']['weight']) == Decimal('60') / Decimal('150')
    assert set(ov_by_cur['USD']['asset_keys']) == {a['key'] for a in usd['assets']}

    # Unverified BETA has reference_quote == None (never treated as failed); ALPHA has error
    alpha_row = usd['assets'][0]['rows'][0]
    beta_row = usd['assets'][1]['rows'][0]
    assert alpha_row['reference_quote']['error'] == 'synthetic verify error'
    assert beta_row['reference_quote'] is None

    # Zero denominator currency does not carry USD numbers and returns None weights
    hkd = ins_by_cur['HKD']
    assert Decimal(hkd['valued_market_value']) == Decimal('0')
    assert hkd['assets'][0]['weight'] is None
    assert hkd['concentration']['largest']['weight'] is None

    # Exact 50% / 30% boundary currency with >3 valued assets (use_top3=True)
    cny = ins_by_cur['CNY']
    assert cny['concentration']['use_top3'] is True
    assert Decimal(cny['concentration']['largest']['weight']) == Decimal('0.5')
    assert Decimal(cny['concentration']['second_largest']['weight']) == Decimal('0.3')
    assert Decimal(cny['concentration']['top3_weight']) == Decimal('0.95')


def test_a3_zero_outbound_network_on_news_and_research_reads(client, monkeypatch, tmp_path):
    c = client
    legacy_dir = tmp_path / 'output' / 'reports'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / 'SOL持仓与交易分析_20261021.md').write_text(
        '## 2. Internal\nsecret\n### 3.3 Market Background\nExcerpt text\n## 4. Next\nhidden\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(main_mod, 'ROOT', tmp_path)
    monkeypatch.setattr(news_desk, 'ROOT', tmp_path)

    assert batch(c, holding(currency='USD', symbol='AAPL', value='500', asset_type='stock', market='US')).status_code == 200
    rid = c.post('/api/reports/all').json()['id']

    def forbid_network(*args, **kwargs):
        raise AssertionError('Outbound network request is strictly forbidden during local news/research reads')

    monkeypatch.setattr(urllib.request, 'urlopen', forbid_network)
    monkeypatch.setattr(main_mod, 'urlopen', forbid_network)
    monkeypatch.setattr(market_mod, 'urlopen', forbid_network)

    assert c.get('/api/dashboard/all').status_code == 200
    assert c.get('/api/news/overview').status_code == 200
    assert c.get('/api/research/reports').status_code == 200
    assert c.get('/api/research/sol-history').status_code == 200
    assert c.get(f'/api/reports/{rid}/download').status_code == 200


def test_a4_owner_isolation_pagination_legacy_excerpt_and_no_sol_auto_attach(client, monkeypatch, tmp_path):
    c = client
    legacy_dir = tmp_path / 'output' / 'reports'
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / 'SOL持仓与交易分析_20261021.md').write_text(
        '## 2. Private Section\nDO-NOT-EXPOSE-BEFORE\n'
        '### 3.3 Synthetic Excerpt\nEXCERPT-ONLY-CONTENT\n'
        '## 4. Tail Section\nDO-NOT-EXPOSE-AFTER\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(main_mod, 'ROOT', tmp_path)
    monkeypatch.setattr(news_desk, 'ROOT', tmp_path)

    # Create OKX/USDT account with SOL position under original 'legacy' owner
    okx_id = c.post('/api/accounts', json={'name': 'OKX USDT', 'platform': 'OKX', 'currency': 'USDT'}).json()['id']
    sol_bid = c.post(
        f'/api/import/{okx_id}',
        files={
            'file': (
                'sol.csv',
                'source_id,occurred_at,kind,symbol,currency,quantity,price,fee,fee_currency\n'
                'dep-usdt,2026-10-10T09:00:00+08:00,DEPOSIT,USDT,USDT,1000,1,0,USDT\n'
                'buy-sol,2026-10-10T10:00:00+08:00,BUY,SOL,USDT,2,150,0,USDT\n',
                'text/csv',
            )
        },
    ).json()['id']
    from app.worker import run_once
    run_once()
    assert c.post(f'/api/batches/{sol_bid}/commit', json={'version': 1}).status_code == 200
    assert c.post('/api/quotes', json={
        'symbol': 'SOL', 'currency': 'USDT', 'price': '170',
        'as_of': '2026-10-23T12:00:00+08:00', 'source': 'QA',
    }).status_code == 200

    # Insert a pre-existing legacy SavedReport that must NEVER be rewritten
    old_ts = datetime(2026, 10, 21, 1, 0, 0, tzinfo=timezone.utc)
    with Session.begin() as s:
        existing_old = SavedReport(
            id=str(uuid4()),
            owner_id='legacy',
            account_id='all',
            ledger_version=0,
            content='# 既有历史报告\n\nPRESERVED-OLD-REPORT-CONTENT',
            created_at=old_ts,
        )
        s.add(existing_old)
        old_rid = existing_old.id

    # Generate new reports WITH SOL holding -> must NOT auto-attach historical SOL excerpt
    new_all_rid = c.post('/api/reports/all').json()['id']
    new_okx_rid = c.post(f'/api/reports/{okx_id}').json()['id']
    new_extra_1 = c.post('/api/reports/all').json()['id']
    new_extra_2 = c.post('/api/reports/all').json()['id']

    for rid in (new_all_rid, new_okx_rid):
        txt = c.get(f'/api/reports/{rid}/download').text
        assert '历史市场背景附件' not in txt
        assert 'EXCERPT-ONLY-CONTENT' not in txt
        assert 'DO-NOT-EXPOSE' not in txt

    # Existing SavedReport remains untouched verbatim
    assert c.get(f'/api/reports/{old_rid}/download').text == '# 既有历史报告\n\nPRESERVED-OLD-REPORT-CONTENT'

    # Legacy owner can read ONLY the restricted 3.3 excerpt
    excerpt_resp = c.get('/api/research/sol-history')
    assert excerpt_resp.status_code == 200
    assert 'EXCERPT-ONLY-CONTENT' in excerpt_resp.text
    assert 'DO-NOT-EXPOSE-BEFORE' not in excerpt_resp.text
    assert 'DO-NOT-EXPOSE-AFTER' not in excerpt_resp.text

    # Stable pagination on /api/research/reports (5 reports total under legacy, limit=2)
    collected_ids = []
    cursor = None
    pages = 0
    while True:
        qs = f'?limit=2&cursor={cursor}' if cursor else '?limit=2'
        r = c.get(f'/api/research/reports{qs}')
        assert r.status_code == 200
        body = r.json()
        assert body['total'] == 5
        assert len(body['legacy_excerpts']) == 1
        assert body['legacy_excerpts'][0]['download_url'] == '/api/research/sol-history'
        assert body['legacy_excerpts'][0]['sha256']
        collected_ids.extend(item['id'] for item in body['items'])
        pages += 1
        if not body['has_more']:
            assert body['next_cursor'] is None
            break
        cursor = body['next_cursor']
        assert cursor
    assert pages == 3
    assert len(collected_ids) == 5 and len(set(collected_ids)) == 5
    assert collected_ids[-1] == old_rid  # oldest report comes last
    assert set(collected_ids) == {old_rid, new_all_rid, new_okx_rid, new_extra_1, new_extra_2}

    # Invalid pagination cursor returns 422
    assert c.get('/api/research/reports?cursor=not-a-valid-cursor').status_code == 422

    # Second owner isolation: create owner_b with its own report, swap IDs -> 404 both ways
    owner_b = str(uuid4())
    with Session.begin() as s:
        s.add(Account(id='acc-b', owner_id=owner_b, name='Owner B', platform='moomoo', currency='USD'))
    monkeypatch.setenv('LOCAL_OWNER', owner_b)

    rid_b = c.post('/api/reports/all').json()['id']
    b_list = c.get('/api/research/reports').json()
    assert b_list['total'] == 1
    assert [i['id'] for i in b_list['items']] == [rid_b]
    assert b_list['legacy_excerpts'] == []

    # Cross-owner access strictly 404
    assert c.get(f'/api/reports/{new_all_rid}/download').status_code == 404
    assert c.get(f'/api/reports/{old_rid}/download').status_code == 404
    assert c.get('/api/research/sol-history').status_code == 404

    # Switch back to legacy -> cannot download owner_b's report
    monkeypatch.setenv('LOCAL_OWNER', 'legacy')
    assert c.get(f'/api/reports/{rid_b}/download').status_code == 404
    assert c.get(f'/api/reports/{new_all_rid}/download').status_code == 200

    # Fail-closed guard when request_owner is None or __no_owner__
    for bad_owner in (None, '__no_owner__', '__anonymous__'):
        tok = request_owner.set(bad_owner)
        try:
            with pytest.raises(HTTPException) as exc:
                news_desk.require_active_owner()
            assert exc.value.status_code == 403
            assert news_desk.load_legacy_sol_excerpt(root=tmp_path) is None
        finally:
            request_owner.reset(tok)
