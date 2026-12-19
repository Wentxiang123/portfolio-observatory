from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads, upload
from test_domain import deposit, row


def holding(**fields):
    return {
        'account_id': None, 'currency': 'CNY', 'symbol': '600519', 'value': '4000',
        'as_of': '2026-10-23T13:00:00+08:00', **fields,
    }


def batch(client, *items, request_id=None):
    return client.post('/api/manual-holdings/batch', json={
        'request_id': request_id or str(uuid4()), 'items': items,
    })


def insights(client):
    return client.get('/api/dashboard/all').json()['portfolio_insights']


def by_currency(client, currency):
    return next(c for c in insights(client)['currencies'] if c['currency'] == currency)


def test_demo_verification_three_cny_holdings(client):
    # Matches the design doc verification table: 4,000 stock (+800), 3,500 ETF (-300), 2,500 fund (cumulative only)
    res = batch(
        client,
        holding(symbol='600519', value='4000', cost='3200', asset_type='stock', market='CN_SH'),
        holding(symbol='510300', value='3500', cost='3800', asset_type='etf', market='CN_SH'),
        holding(symbol='000001', value='2500', profit='200', profit_kind='cumulative', asset_type='fund', market='FUND_CN'),
    )
    assert res.status_code == 200

    cny = by_currency(client, 'CNY')
    assert Decimal(cny['valued_market_value']) == Decimal('10000')
    assert Decimal(cny['cash']) == Decimal('0')
    assert Decimal(cny['total_with_cash']) == Decimal('10000')
    assert cny['complete_valuation'] is True
    assert cny['valued_asset_count'] == 3 and cny['unvalued_asset_count'] == 0

    # Known holding P&L = +800 + (-300) = +500; coverage = 7500 / 10000 = 0.75
    assert Decimal(cny['known_holding_pnl']) == Decimal('500')
    assert Decimal(cny['pnl_covered_value']) == Decimal('7500')
    assert Decimal(cny['pnl_coverage']) == Decimal('0.75')
    assert Decimal(cny['pnl_excluded_value']) == Decimal('2500')
    assert cny['pnl_included_rows'] == 2 and cny['pnl_excluded_rows'] == 1

    # Concentration: <= 3 valued assets -> use_top3 is False, largest=600519 (40%), second=510300 (35%)
    conc = cny['concentration']
    assert conc['use_top3'] is False
    assert conc['largest']['symbol'] == '600519' and Decimal(conc['largest']['weight']) == Decimal('0.4')
    assert conc['second_largest']['symbol'] == '510300' and Decimal(conc['second_largest']['weight']) == Decimal('0.35')

    # P&L ranking: 600519 (+800) before 510300 (-300); cumulative-only fund excluded
    assert cny['pnl_ranking_keys'] == ['stock:CN_SH:CNY:600519.SS', 'stock:CN_SH:CNY:510300.SS']

    # ETF and stock are distinct display categories while keeping canonical stock:CN_SH key
    cats = {c['category']: c for c in cny['categories']}
    assert set(cats.keys()) == {'stock', 'etf', 'fund'}
    assert Decimal(cats['stock']['weight']) == Decimal('0.4')
    assert Decimal(cats['etf']['weight']) == Decimal('0.35')
    assert Decimal(cats['fund']['weight']) == Decimal('0.25')
    assert cats['fund']['holding_pnl'] is None

    etf_asset = next(a for a in cny['assets'] if a['symbol'] == '510300')
    assert etf_asset['key'] == 'stock:CN_SH:CNY:510300.SS'
    assert etf_asset['display_category'] == 'etf'
    fund_asset = next(a for a in cny['assets'] if a['symbol'] == '000001')
    assert fund_asset['holding_pnl'] is None
    assert fund_asset['holding_pnl_status'] == 'none'
    assert any('累计收益' in reason for reason in fund_asset['holding_pnl_excluded_reasons'])


def test_manual_only_source_free_single_value_and_zero_denominator(client):
    # 1. Single source-free market-value-only holding: structure & scenario work, P&L is None (never 0)
    assert batch(client, holding(currency='CNY', symbol='ONLYVAL', value='5000')).status_code == 200
    cny = by_currency(client, 'CNY')
    assert Decimal(cny['valued_market_value']) == Decimal('5000')
    assert cny['known_holding_pnl'] is None
    assert Decimal(cny['pnl_coverage']) == Decimal('0')
    assert cny['unclassified_asset_count'] == 1
    only = cny['assets'][0]
    assert Decimal(only['weight']) == Decimal('1')
    assert only['display_category'] == 'unclassified'
    assert only['scenario_eligible'] is True
    assert only['rows'][0]['has_source'] is False and only['rows'][0]['platform'] is None

    # 2. Zero-value currency denominator: percentages must be None (no division by zero), while holding P&L = -100 is preserved
    assert batch(
        client,
        holding(currency='HKD', symbol='ZERO', value='0', cost='100', asset_type='stock', market='HK'),
    ).status_code == 200
    hkd = by_currency(client, 'HKD')
    assert Decimal(hkd['valued_market_value']) == Decimal('0')
    assert hkd['valued_asset_count'] == 1
    assert Decimal(hkd['known_holding_pnl']) == Decimal('-100')
    assert hkd['pnl_coverage'] is None
    assert hkd['concentration']['largest']['weight'] is None
    assert hkd['assets'][0]['weight'] is None


def test_same_symbol_cross_currency_not_mislabeled_stock_token_and_explicit_mark(client):
    # Regression: USD stock SOL + USDT crypto spot SOL must NOT label crypto SOL as stock_token;
    # X suffix alone (AAPLX) must NOT infer stock_token; only explicit annotation marks stock_token.
    res = batch(
        client,
        holding(currency='USD', symbol='SOL', value='1000', cost='800', asset_type='stock', market='US'),
        holding(currency='USDT', symbol='SOL', value='500', cost='400', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT'),
        holding(currency='USD', symbol='AAPL', value='300', asset_type='crypto', market='CRYPTO', market_symbol='AAPLX'),
        holding(currency='USD', symbol='NVDA', value='400', asset_type='crypto', market='CRYPTO', market_symbol='NVDAX', note='股票代币'),
    )
    assert res.status_code == 200

    usdt = by_currency(client, 'USDT')
    sol_crypto = next(a for a in usdt['assets'] if a['symbol'] == 'SOL')
    assert sol_crypto['display_category'] == 'crypto'
    assert sol_crypto['crypto_tag'] is None
    assert sol_crypto['rows'][0]['crypto_tag'] is None

    usd = by_currency(client, 'USD')
    sol_stock = next(a for a in usd['assets'] if a['symbol'] == 'SOL')
    assert sol_stock['display_category'] == 'stock' and sol_stock['crypto_tag'] is None
    aapl_crypto = next(a for a in usd['assets'] if a['symbol'] == 'AAPL')
    assert aapl_crypto['display_category'] == 'crypto' and aapl_crypto['crypto_tag'] is None
    nvda_token = next(a for a in usd['assets'] if a['symbol'] == 'NVDA')
    assert nvda_token['display_category'] == 'crypto' and nvda_token['crypto_tag'] == 'stock_token'
    usd_crypto_cat = next(c for c in usd['categories'] if c['category'] == 'crypto')
    assert usd_crypto_cat['has_stock_token'] is True
    assert usdt['categories'][0]['has_stock_token'] is False


def test_etf_and_stock_display_distinction_preserves_existing_canonical_key(client):
    from app.db import Instrument, Session

    bid = upload(client, [deposit(), row(id='buy-spy', symbol='SPY', q='2', p='100')])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert client.post(
        '/api/quotes',
        json={'symbol': 'SPY', 'currency': 'USD', 'price': '120', 'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA'},
    ).status_code == 200
    with Session.begin() as s:
        s.add(Instrument(
            account_id='test', symbol='SPY', currency='USD',
            asset_type='etf', market='US', provider_symbol='SPY', enabled=0,
        ))

    # Second SPY holding as source-free manual (even tagged stock) still aggregates under stock:US:USD:SPY and displays as ETF
    assert batch(
        client,
        holding(currency='USD', symbol='SPY', value='360', cost='300', quantity='3', asset_type='stock', market='US'),
        holding(currency='USD', symbol='AAPL', value='400', cost='350', quantity='2', asset_type='stock', market='US'),
    ).status_code == 200

    usd = by_currency(client, 'USD')
    spy = next(a for a in usd['assets'] if a['symbol'] == 'SPY')
    assert spy['key'] == 'stock:US:USD:SPY'
    assert spy['row_count'] == 2
    assert spy['display_category'] == 'etf'
    assert Decimal(spy['known_value']) == Decimal('600')  # 240 ledger + 360 manual, summed once
    assert Decimal(spy['holding_pnl']) == Decimal('100')  # +40 ledger + +60 manual

    aapl = next(a for a in usd['assets'] if a['symbol'] == 'AAPL')
    assert aapl['display_category'] == 'stock'

    # Cash (800 USD remaining in ledger) is now included in position weight denominator (600 + 400 + 800 = 1800)
    assert Decimal(usd['cash']) == Decimal('800')
    assert Decimal(usd['valued_market_value']) == Decimal('1000')
    assert Decimal(usd['total_with_cash']) == Decimal('1800')
    assert abs(Decimal(usd['cash_weight']) - Decimal('800') / Decimal('1800')) < Decimal('1e-18')
    cats = {c['category']: c for c in usd['categories']}
    assert set(cats.keys()) == {'cash', 'etf', 'stock'}
    assert abs(Decimal(cats['cash']['weight']) - Decimal('800') / Decimal('1800')) < Decimal('1e-18')
    assert abs(Decimal(cats['etf']['weight']) - Decimal('600') / Decimal('1800')) < Decimal('1e-18')
    assert abs(Decimal(cats['stock']['weight']) - Decimal('400') / Decimal('1800')) < Decimal('1e-18')


def test_mixed_conflict_partial_valuation_partial_pnl_mixed_dates_derivatives_and_top3(client):
    from app.db import Instrument, Session

    # 1. Ledger AAA (buy 1 @ 100, quote 110 -> value 110, pnl +10) + Ledger TSLA (missing quote) + Ledger META (missing quote)
    bid = upload(client, [
        deposit('2000'),
        row(id='buy-aaa', symbol='AAA', q='1', p='100'),
        row(id='buy-tsla', symbol='TSLA', q='1', p='200'),
        row(id='buy-meta', symbol='META', q='1', p='300'),
    ])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert client.post(
        '/api/quotes',
        json={'symbol': 'AAA', 'currency': 'USD', 'price': '110', 'as_of': '2026-10-20T12:00:00+08:00', 'source': 'QA'},
    ).status_code == 200
    with Session.begin() as s:
        s.add_all([
            Instrument(account_id='test', symbol='AAA', currency='USD', asset_type='stock', market='US', provider_symbol='AAA', enabled=0),
            Instrument(account_id='test', symbol='TSLA', currency='USD', asset_type='stock', market='US', provider_symbol='TSLA', enabled=0),
            Instrument(account_id='test', symbol='META', currency='USD', asset_type='stock', market='US', provider_symbol='META', enabled=0),
        ])

    moomoo = client.post('/api/accounts', json={'name': 'moomoo · USD', 'platform': 'moomoo', 'currency': 'USD'}).json()['id']

    # Add conflicting manual on 'test' AAA (ledger initially chosen), partial-P&L MSFT across 2 dates,
    # partial-valuation TSLA (manual 400 + ledger missing quote), plus 4th valued asset NVDA for top3, plus USDT derivative
    assert batch(
        client,
        holding(account_id='test', currency='USD', symbol='AAA', value='150', cost='100', asset_type='stock', market='US', source_choice='ledger', as_of='2026-10-23T10:00:00+08:00'),
        holding(account_id=moomoo, currency='USD', symbol='MSFT', value='4000', cost='3200', asset_type='stock', market='US', as_of='2026-10-20T12:00:00+08:00'),
        holding(account_id=None, currency='USD', symbol='MSFT', value='1000', asset_type='stock', market='US', as_of='2026-10-23T12:00:00+08:00'),
        holding(account_id=None, currency='USD', symbol='TSLA', value='400', cost='300', asset_type='stock', market='US', as_of='2026-10-23T12:00:00+08:00'),
        holding(account_id=None, currency='USD', symbol='NVDA', value='500', cost='450', asset_type='stock', market='US', as_of='2026-10-23T12:00:00+08:00'),
        holding(account_id=None, currency='USDT', symbol='SOL-USDT-SWAP', value='250', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT-SWAP'),
    ).status_code == 200

    usd = by_currency(client, 'USD')
    # Valued assets: MSFT (5000) + NVDA (500) + TSLA (400 partial) + AAA (110 ledger) = 6010; META is unvalued
    assert Decimal(usd['valued_market_value']) == Decimal('6010')
    assert Decimal(usd['cash']) == Decimal('1400')
    assert usd['complete_valuation'] is False
    assert usd['missing_value_rows'] == 2  # TSLA ledger + META ledger
    assert usd['valued_asset_count'] == 4 and usd['unvalued_asset_count'] == 1
    assert usd['mixed_dates'] is True and usd['mixed_as_of'] is True
    assert usd['as_of_min'] != usd['as_of_max']

    # Top-3 concentration (> 3 valued assets -> use_top3 is True)
    assert usd['concentration']['use_top3'] is True
    assert Decimal(usd['concentration']['top3_value']) == Decimal('5900')  # 5000 + 500 + 400
    assert [a['symbol'] for a in usd['concentration']['top3_assets']] == ['MSFT', 'NVDA', 'TSLA']

    # Partial holding P&L inside MSFT: 4000 covered (+800), 1000 excluded -> 80% asset coverage
    msft = next(a for a in usd['assets'] if a['symbol'] == 'MSFT')
    assert msft['holding_pnl_status'] == 'partial'
    assert Decimal(msft['holding_pnl']) == Decimal('800')
    assert Decimal(msft['holding_pnl_coverage']) == Decimal('0.8')

    # TSLA partial valuation + META unvalued
    tsla = next(a for a in usd['assets'] if a['symbol'] == 'TSLA')
    assert tsla['partial_valuation'] is True and tsla['scenario_eligible'] is True
    assert tsla['holding_pnl_status'] == 'partial' and Decimal(tsla['holding_pnl']) == Decimal('100')
    meta = next(a for a in usd['assets'] if a['symbol'] == 'META')
    assert meta['known_value'] is None and meta['weight'] is None and meta['scenario_eligible'] is False

    # Currency known holding P&L: MSFT (+800) + TSLA (+100) + NVDA (+50) + AAA (+10) = +960; covered value = 4000+400+500+110 = 5010
    assert Decimal(usd['known_holding_pnl']) == Decimal('960')
    assert Decimal(usd['pnl_covered_value']) == Decimal('5010')

    # Switch AAA conflict to manual -> insights update immediately (valued_market_value +40 = 6050, holding_pnl +40 = 1000)
    hv = client.get('/api/dashboard/all').json()['holding_view']
    aaa_manual = next(m for m in hv['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert batch(
        client,
        holding(
            account_id='test', currency='USD', symbol='AAA', value='150', cost='100',
            asset_type='stock', market='US', source_choice='manual', expected_id=aaa_manual['id'],
            as_of='2026-10-23T10:00:00+08:00',
        ),
    ).status_code == 200
    usd_after = by_currency(client, 'USD')
    assert Decimal(usd_after['valued_market_value']) == Decimal('6050')
    assert Decimal(usd_after['known_holding_pnl']) == Decimal('1000')

    # Derivative in USDT flagged ineligible for long-only scenario simulation
    usdt = by_currency(client, 'USDT')
    assert usdt['derivative_asset_count'] == 1
    swap = usdt['assets'][0]
    assert swap['is_derivative'] is True and swap['crypto_tag'] == 'derivative'
    assert swap['scenario_eligible'] is False and swap['scenario_ineligible_reason']

    # News overview stays aligned 1:1 on asset keys per currency without duplicating valuation fields
    news_ov = client.get('/api/news/overview').json()
    ins_after = insights(client)
    ov_by_cur = {c['currency']: c for c in news_ov['currencies']}
    ins_by_cur = {c['currency']: c for c in ins_after['currencies']}
    assert set(ov_by_cur.keys()) == set(ins_by_cur.keys())
    for cur_code, cur_ins in ins_by_cur.items():
        assert set(ov_by_cur[cur_code]['asset_keys']) == {a['key'] for a in cur_ins['assets']}
    assert news_ov['assets_by_key'][swap['key']]['has_research_entry'] is False
