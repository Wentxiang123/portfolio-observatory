"""Isolated regression tests for MYR currency and Bursa Malaysia (MY) market support."""
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app import fx, instrument_resolver, market as market_mod
from app.manual_holdings import canonical_instrument
from app.research_profiles import ALLOWED_MARKETS


def test_myr_fx_and_market_definitions():
    assert 'MYR' in fx.COMMON_FX_CURRENCIES
    rates = {'USD': '1', 'CNY': '7.20', 'MYR': '4.45'}
    usd_to_myr = fx.convert_amount(Decimal('100'), 'USD', 'MYR', rates)
    assert usd_to_myr == Decimal('445')
    myr_to_cny = fx.convert_amount(Decimal('445'), 'MYR', 'CNY', rates)
    assert myr_to_cny is not None
    assert abs(myr_to_cny - Decimal('720')) < Decimal('0.0001')

    assert 'MY' in market_mod.MARKETS
    cal_code, tz_name, cur = market_mod.MARKETS['MY']
    assert (cal_code, tz_name, cur) == ('XKLS', 'Asia/Kuala_Lumpur', 'MYR')
    assert market_mod.calendar('MY') is not None
    assert 'MY' in ALLOWED_MARKETS

    mapping = market_mod.Mapping(asset_type='stock', market='MY', provider_symbol='1155.KL', enabled=True)
    assert mapping.market == 'MY'


def test_myr_canonical_and_instrument_resolver_helpers():
    res1 = canonical_instrument('stock', 'MY', None, '1155', 'MYR')
    res2 = canonical_instrument('stock', 'MY', '1155.KL', '1155', 'MYR')
    assert res1 == ('stock:MY:MYR:1155.KL', '1155.KL')
    assert res2 == ('stock:MY:MYR:1155.KL', '1155.KL')
    # Wrong currency for MY market must not falsely canonicalize
    assert canonical_instrument('stock', 'MY', None, '1155', 'USD') is None

    assert instrument_resolver._infer_yahoo_market('1155.KL', 'KLS', 'MYR') == 'MY'
    assert instrument_resolver._format_yahoo_query('1155', 'MY') == '1155.KL'
    assert instrument_resolver._format_yahoo_query('1155.KL', 'MY') == '1155.KL'
    assert instrument_resolver._yahoo_symbol_matches('1155.KL', '1155.KL', 'MY') is True
    assert instrument_resolver._yahoo_symbol_matches('1155.HK', '1155.KL', 'MY') is False


def test_myr_end_to_end_holdings_insights_news_and_template(client):
    # 1. Template endpoint supports MYR with Bursa example
    tpl = client.get('/api/template?currency=MYR')
    assert tpl.status_code == 200
    assert '1155' in tpl.text and ',MYR,' in tpl.text

    # 2. Create a MYR brokerage account + a source-free MYR holding of the same Bursa stock (1155 / 1155.KL)
    acc = client.post('/api/accounts', json={'name': 'Moomoo MY', 'platform': 'moomoo', 'currency': 'MYR'})
    assert acc.status_code == 200
    myr_acc_id = acc.json()['id']

    resp = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': myr_acc_id,
                'currency': 'MYR',
                'symbol': '1155',
                'value': '10200',
                'profit': '400',
                'profit_kind': 'holding',
                'asset_type': 'stock',
                'market': 'MY',
                'market_symbol': '1155.KL',
                'as_of': '2026-10-23T15:00:00+08:00',
            },
            {
                'account_id': None,
                'currency': 'MYR',
                'symbol': '1155',
                'value': '5100',
                'profit': '200',
                'profit_kind': 'holding',
                'asset_type': 'stock',
                'market': 'MY',
                'market_symbol': '1155',
                'as_of': '2026-10-23T15:00:00+08:00',
            },
        ],
    })
    assert resp.status_code == 200, resp.text

    # 3. Dashboard holding_view & portfolio_insights include MYR and aggregate both 1155 rows
    dash = client.get('/api/dashboard/all').json()
    myr_groups = [g for g in dash['holding_view']['groups'] if g['currency'] == 'MYR']
    assert len(myr_groups) == 1
    assert Decimal(myr_groups[0]['total_value']) == Decimal('15300')
    myr_assets = [a for a in dash['holding_view']['assets'] if a['currency'] == 'MYR']
    assert len(myr_assets) == 1
    asset = myr_assets[0]
    assert asset['key'] == 'stock:MY:MYR:1155.KL'
    assert asset['row_count'] == 2
    assert Decimal(asset['profit']) == Decimal('600')

    myr_insights = [c for c in dash['portfolio_insights']['currencies'] if c['currency'] == 'MYR']
    assert len(myr_insights) == 1
    assert Decimal(myr_insights[0]['valued_market_value']) == Decimal('15300')

    # 4. News Desk routes Bursa Malaysia stock to official Bursa Malaysia announcements portal
    ov = client.get('/api/news/overview')
    assert ov.status_code == 200
    ov_data = ov.json()
    assert any(c['currency'] == 'MYR' for c in ov_data['currencies'])
    news_asset = ov_data['assets_by_key']['stock:MY:MYR:1155.KL']
    urls = [item['url'] for item in news_asset['research_entries']]
    assert any('bursamalaysia.com' in u for u in urls), urls
