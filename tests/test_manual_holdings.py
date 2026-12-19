from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads, upload
from test_domain import deposit, row


def holding(**fields):
    return {
        'account_id': 'test', 'symbol': 'AAA', 'value': '120',
        'as_of': '2026-10-23T13:00:00+08:00', **fields,
    }


def batch(client, *items, request_id=None):
    return client.post('/api/manual-holdings/batch', json={
        'request_id': request_id or str(uuid4()), 'items': items,
    })


def current(client):
    return client.get('/api/dashboard/all').json()['holding_view']


def test_batch_preview_versions_idempotency_and_archive(client):
    items = [holding(symbol=' aaa ', cost='100', quantity='1.25'), holding(symbol='000001', value='40.50')]
    preview = client.post('/api/manual-holdings/preview', json={'items': items})
    assert preview.json() == {'saved': 2}
    assert current(client)['manual_items'] == []
    key = str(uuid4())
    assert batch(client, *items, request_id=key).json() == {'saved': 2, 'replayed': False}
    assert batch(client, *items, request_id=key).json() == {'saved': 2, 'replayed': True}
    assert batch(client, holding(value='100'), request_id=key).status_code == 409

    view = current(client)
    assert Decimal(view['groups'][0]['total_value']) == Decimal('160.50')
    first = next(item for item in view['manual_items'] if item['symbol'] == 'AAA')
    assert Decimal(next(p['return'] for p in view['positions'] if p['symbol'] == 'AAA')) == Decimal('.20')
    assert batch(client, holding(value='125')).status_code == 409
    assert batch(client, holding(value='125', expected_id=first['id'])).status_code == 200
    history = client.get('/api/manual-holdings/test/AAA/history').json()
    assert [Decimal(item['value']) for item in history] == [125, 120]

    assert batch(client, holding(value='125', expected_id=history[0]['id'], archived=True)).status_code == 200
    assert [p['symbol'] for p in current(client)['positions']] == ['000001']
    archived = client.get('/api/manual-holdings/test/AAA/history').json()[0]
    assert archived['archived']
    assert batch(client, holding(value='125', expected_id=archived['id'])).status_code == 200
    assert {p['symbol'] for p in current(client)['positions']} == {'000001', 'AAA'}


def test_invalid_batch_does_not_partially_save_and_reports_row(client):
    invalid = batch(client, holding(), holding(symbol='BBB', value='-1'))
    assert invalid.status_code == 422
    assert invalid.json()['detail'][0]['loc'] == ['body', 'items', 1, 'value']
    duplicate = batch(client, holding(), holding(symbol='aaa'))
    assert duplicate.status_code == 422
    assert duplicate.json()['detail']['issues'][0]['row'] == 2
    assert batch(client, holding(), holding(account_id='missing')).status_code == 422
    assert not current(client)['manual_items']


def test_source_selection_and_later_import_preserve_transaction_ledger(client):
    assert batch(client, holding()).status_code == 200
    bid = upload(client, [deposit(), row()])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    quote = {'symbol': 'AAA', 'currency': 'USD', 'price': '110',
             'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA'}
    assert client.post('/api/quotes', json=quote).status_code == 200
    d = client.get('/api/dashboard/all').json()
    view = d['holding_view']
    assert view['positions'][0]['source'] == 'ledger' and view['positions'][0]['needs_choice']
    assert Decimal(view['groups'][0]['total_value']) == 1010
    manual = view['manual_items'][0]

    refused = batch(client, holding(symbol='NEW'), holding(expected_id=manual['id']))
    assert refused.status_code == 409
    assert refused.json()['detail']['issues'][0]['row'] == 2
    assert len(current(client)['manual_items']) == 1

    chosen = holding(expected_id=manual['id'], source_choice='manual')
    assert batch(client, chosen).status_code == 200
    changed = client.get('/api/dashboard/all').json()
    assert changed['holding_view']['positions'][0]['source'] == 'manual'
    assert len(changed['holding_view']['positions']) == 1
    assert Decimal(changed['holding_view']['groups'][0]['total_value']) == 1020
    for key in ('event_count', 'known_value', 'total_pnl', 'ledger_version'):
        assert changed[key] == d[key]
    latest = changed['holding_view']['manual_items'][0]
    assert batch(client, holding(expected_id=latest['id'], source_choice='ledger')).status_code == 200
    assert current(client)['positions'][0]['source'] == 'ledger'
    latest = current(client)['manual_items'][0]
    assert batch(client, holding(expected_id=latest['id'], archived=True)).status_code == 200
    archived = current(client)['manual_items'][0]
    assert batch(client, holding(expected_id=archived['id'])).status_code == 409
    assert batch(client, holding(expected_id=archived['id'], source_choice='manual')).status_code == 200


def test_an_imported_position_can_have_its_own_market_link(client):
    bid = upload(client, [deposit(), row()])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    url = 'https://example.com/chart/AAA'
    response = client.put('/api/holding-links', json={'account_id': 'test', 'symbol': 'AAA', 'url': url})
    assert response.json() == {'market_url': url}
    view = current(client)
    assert view['manual_items'] == []
    assert view['positions'][0]['market_url'] == url


def test_separate_currency_accounts_market_binding_and_slash_symbol(client):
    other = client.post('/api/accounts', json={'name': 'other', 'platform': 'Other', 'currency': 'CNY'}).json()['id']
    assert batch(
        client, holding(symbol='SOL/USDT', profit='-5', profit_kind='holding'),
        holding(account_id=other, symbol='SOL/USDT', value='500'),
    ).status_code == 200
    assert len(client.get('/api/manual-holdings/test/SOL%2FUSDT/history').json()) == 1
    view = current(client)
    assert len(view['positions']) == 2
    assert {g['currency']: Decimal(g['total_value']) for g in view['groups']} == {'CNY': 500, 'USD': 120}
    link = {'account_id': 'test', 'symbol': 'SOL/USDT'}
    for url in (
        'https://example.com/chart?balance=1', 'javascript:alert(1)',
        'https://user@market.example/SOL', 'https://127.0.0.1/chart',
    ):
        assert client.put('/api/holding-links', json={**link, 'url': url}).status_code == 422
    url = 'https://example.com/chart/SOL-USDT'
    assert client.put('/api/holding-links', json={**link, 'url': url}).json() == {'market_url': url}
    assert next(p['market_url'] for p in current(client)['positions'] if p['account_id'] == 'test') == url
    assert client.put('/api/holding-links', json={**link, 'url': None}).json() == {'market_url': None}


def test_source_free_holding_lifecycle_without_creating_accounts(client):
    accounts_before = client.get('/api/accounts').json()

    # Missing currency for source-free holding -> 422 on currency
    missing_cur = batch(client, holding(account_id=None, symbol='000001', value='100'))
    assert missing_cur.status_code == 422
    assert missing_cur.json()['detail']['issues'][0]['field'] == 'currency'

    # Currency mismatch with real account -> 422
    mismatch = batch(client, holding(account_id='test', currency='CNY', symbol='000001', value='100'))
    assert mismatch.status_code == 422
    assert mismatch.json()['detail']['issues'][0]['field'] == 'currency'

    # Currency mismatch with explicit unassigned prefix -> 422
    unassigned_mismatch = batch(
        client, holding(account_id='unassigned:USD', currency='CNY', symbol='000001', value='100')
    )
    assert unassigned_mismatch.status_code == 422
    assert unassigned_mismatch.json()['detail']['issues'][0]['field'] == 'currency'

    # Duplicate source-free (currency, symbol) in same batch -> 422
    dup = batch(
        client,
        holding(account_id=None, currency='CNY', symbol='000001', value='100'),
        holding(account_id='', currency='cny', symbol=' 000001 ', value='200'),
    )
    assert dup.status_code == 422
    assert dup.json()['detail']['issues'][0]['row'] == 2

    items = [
        holding(
            account_id=None, currency='cny', symbol='000001', value='12500.50',
            cost='12000', asset_type='fund', market='FUND_CN', note='定投记录',
        ),
        holding(
            account_id='', currency='USDT', symbol='SOL/USDT', value='0',
            cost='0', quantity='0', asset_type='crypto', market='CRYPTO',
        ),
    ]
    preview = client.post('/api/manual-holdings/preview', json={'items': items})
    assert preview.status_code == 200 and preview.json() == {'saved': 2}
    assert current(client)['manual_items'] == []

    req_id = str(uuid4())
    assert batch(client, *items, request_id=req_id).json() == {'saved': 2, 'replayed': False}
    assert batch(client, *items, request_id=req_id).json() == {'saved': 2, 'replayed': True}
    assert batch(
        client, holding(account_id=None, currency='CNY', symbol='000001', value='1'), request_id=req_id
    ).status_code == 409

    # Never creates an Other or synthetic account
    assert client.get('/api/accounts').json() == accounts_before

    view = current(client)
    fund = next(p for p in view['positions'] if p['symbol'] == '000001')
    fund_aid = fund['account_id']
    assert fund_aid.startswith('unassigned:CNY:')
    assert fund['has_source'] is False
    assert fund['platform'] is None
    assert fund['account_name'] is None
    assert fund['currency'] == 'CNY'
    assert fund['note'] == '定投记录'

    # Zero vs missing: value=0, cost=0, quantity=0 are preserved as '0', return is None (no /0)
    zero_pos = next(p for p in view['positions'] if p['symbol'] == 'SOL/USDT')
    zero_aid = zero_pos['account_id']
    assert zero_aid.startswith('unassigned:USDT:')
    assert Decimal(zero_pos['value']) == 0
    assert Decimal(zero_pos['cost']) == 0
    assert Decimal(zero_pos['quantity']) == 0
    assert Decimal(zero_pos['profit']) == 0
    assert zero_pos['return'] is None

    # Stale update without expected_id -> 409 (both typed and short unclassified)
    assert batch(client, holding(account_id=None, currency='CNY', symbol='000001', value='13000')).status_code == 409
    assert batch(
        client,
        holding(account_id=None, currency='CNY', symbol='000001', value='13000', asset_type='fund', market='FUND_CN'),
    ).status_code == 409

    # Update source-free holding without acquiring a fake brokerage name
    fund_manual = next(m for m in view['manual_items'] if m['symbol'] == '000001')
    updated = batch(
        client,
        holding(
            account_id=None, currency='CNY', symbol='000001', value='13000',
            cost='12000', asset_type='fund', market='FUND_CN', expected_id=fund_manual['id'],
        ),
    )
    assert updated.status_code == 200
    assert client.get('/api/accounts').json() == accounts_before

    # History works for unassigned:<CURRENCY>:<slot> and slash symbols
    history = client.get(f'/api/manual-holdings/{fund_aid}/000001/history').json()
    assert [Decimal(h['value']) for h in history] == [Decimal('13000'), Decimal('12500.50')]
    assert all(h['has_source'] is False and h['platform'] is None and h['account_name'] is None for h in history)
    from urllib.parse import quote as urlquote
    slash_history = client.get(f'/api/manual-holdings/{urlquote(zero_aid, safe="")}/SOL%2FUSDT/history').json()
    assert len(slash_history) == 1 and slash_history[0]['currency'] == 'USDT'
    assert client.get('/api/manual-holdings/missing-account/000001/history').status_code == 404

    # Holding links work for source-free holdings (both account_id=None+currency when unique, and explicit source-free ID)
    link_url = 'https://fund.eastmoney.com/000001.html'
    assert client.put(
        '/api/holding-links', json={'account_id': None, 'currency': 'CNY', 'symbol': '000001', 'url': link_url}
    ).json() == {'market_url': link_url}
    assert next(p['market_url'] for p in current(client)['positions'] if p['symbol'] == '000001') == link_url
    assert client.put(
        '/api/holding-links', json={'account_id': fund_aid, 'symbol': '000001', 'url': None}
    ).json() == {'market_url': None}

    # Archive & restore preserve source-free state and reuse existing ID
    assert batch(
        client,
        holding(
            account_id=fund_aid, currency='CNY', symbol='000001', value='13000',
            asset_type='fund', market='FUND_CN', expected_id=history[0]['id'], archived=True,
        ),
    ).status_code == 200
    assert all(p['symbol'] != '000001' for p in current(client)['positions'])
    archived = client.get(f'/api/manual-holdings/{fund_aid}/000001/history').json()[0]
    assert archived['archived'] is True and archived['platform'] is None
    assert batch(
        client,
        holding(
            account_id=fund_aid, symbol='000001', value='13000',
            asset_type='fund', market='FUND_CN', expected_id=archived['id'],
        ),
    ).status_code == 200
    restored = next(p for p in current(client)['positions'] if p['symbol'] == '000001')
    assert restored['account_id'] == fund_aid
    assert restored['has_source'] is False and restored['platform'] is None and restored['account_name'] is None


def test_confirmed_instrument_cross_source_aggregation_and_non_merging_guards(client):
    moomoo = client.post('/api/accounts', json={'name': 'moomoo · 美股', 'platform': 'moomoo', 'currency': 'USD'}).json()['id']
    alipay = client.post('/api/accounts', json={'name': '支付宝 · 基金', 'platform': 'Alipay', 'currency': 'CNY'}).json()['id']
    okx = client.post('/api/accounts', json={'name': 'OKX · 现货', 'platform': 'OKX', 'currency': 'USDT'}).json()['id']
    okx_usd = client.post('/api/accounts', json={'name': 'OKX · USD', 'platform': 'OKX', 'currency': 'USD'}).json()['id']
    hk_acc = client.post('/api/accounts', json={'name': '港股券商', 'platform': 'Other', 'currency': 'HKD'}).json()['id']
    cn_acc = client.post('/api/accounts', json={'name': 'A股券商', 'platform': 'Other', 'currency': 'CNY'}).json()['id']

    items = [
        # 1. Confirmed US stock AAPL across moomoo + source-free -> MERGE
        holding(account_id=moomoo, symbol='AAPL', value='1000', cost='800', quantity='5', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='AAPL', value='600', cost='500', quantity='3', asset_type='stock', market='US'),
        # 2. Stock token AAPL in USD crypto -> MUST NOT merge with US stock AAPL
        holding(account_id=okx_usd, symbol='AAPL', value='250', asset_type='crypto', market='CRYPTO'),
        # 3. US stock share classes: BRK.B + BRK-B MERGE; BRK.A stays separate
        holding(account_id=moomoo, symbol='BRK.B', value='400', cost='350', quantity='1', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='BRK-B', value='400', cost='350', quantity='1', asset_type='stock', market='US'),
        holding(account_id=moomoo, symbol='BRK.A', value='900', cost='800', quantity='1', asset_type='stock', market='US'),
        # 4. HK stock 0700 + 0700.HK -> MERGE into 0700.HK
        holding(account_id=hk_acc, symbol='0700', value='3000', cost='2500', quantity='10', asset_type='stock', market='HK'),
        holding(account_id=None, currency='HKD', symbol='0700.HK', value='1500', cost='1200', quantity='5', asset_type='stock', market='HK'),
        # 5. CN mutual fund 000001 across Alipay + source-free -> MERGE;
        #    Ping An Bank 000001 (CN_SZ stock) and Fund 000002 (different share class) MUST NOT merge
        holding(account_id=alipay, symbol='000001', value='5000', cost='4500', quantity='4000', asset_type='fund', market='FUND_CN'),
        holding(account_id=None, currency='CNY', symbol='000001', value='3000', cost='2700', quantity='2400', asset_type='fund', market='FUND_CN'),
        holding(account_id=cn_acc, symbol='000001', value='8000', cost='7600', quantity='800', asset_type='stock', market='CN_SZ'),
        holding(account_id=alipay, symbol='000002', value='2000', asset_type='fund', market='FUND_CN'),
        # 6. Fund share classes US (VFIAX vs VFINX) -> MUST NOT merge
        holding(account_id=None, currency='USD', symbol='VFIAX', value='1000', asset_type='fund', market='US'),
        holding(account_id=None, currency='USD', symbol='VFINX', value='1000', asset_type='fund', market='US'),
        # 7. Crypto spot SOL (USDT) across OKX + source-free -> MERGE;
        #    SOL in USD (different currency) and SOL-USDT-SWAP (derivative) MUST NOT merge
        holding(account_id=okx, symbol='SOL', value='500', cost='400', quantity='4', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT'),
        holding(account_id=None, currency='USDT', symbol='SOL', value='250', cost='200', quantity='2', asset_type='crypto', market='CRYPTO'),
        holding(account_id=None, currency='USD', symbol='SOL', value='300', asset_type='crypto', market='CRYPTO'),
        holding(account_id=okx, symbol='SOL-USDT-SWAP', value='100', asset_type='crypto', market='CRYPTO', market_symbol='SOL-USDT-SWAP'),
        # 8. Ambiguous unconfirmed same ticker across two sources -> MUST NOT merge
        holding(account_id=moomoo, symbol='AMBIG', value='100', asset_type='other', market=''),
        holding(account_id=None, currency='USD', symbol='AMBIG', value='200', asset_type='other', market=''),
    ]
    assert batch(client, *items).status_code == 200

    view = current(client)
    assets_by_key = {a['key']: a for a in view['assets']}

    # Merged AAPL US stock
    aapl_stock = assets_by_key['stock:US:USD:AAPL']
    assert aapl_stock['confirmed'] is True
    assert aapl_stock['row_count'] == 2
    assert Decimal(aapl_stock['value']) == Decimal('1600')
    assert Decimal(aapl_stock['cost']) == Decimal('1300')
    assert Decimal(aapl_stock['quantity']) == Decimal('8')
    assert Decimal(aapl_stock['profit']) == Decimal('300')
    assert aapl_stock['profit_kind'] == 'holding'

    # Separate AAPL USD stock token (uncertain crypto ticker -> unconfirmed, never merges)
    aapl_token = next(a for a in view['assets'] if a['symbol'] == 'AAPL' and a['asset_type'] == 'crypto')
    assert aapl_token['confirmed'] is False
    assert aapl_token['row_count'] == 1
    assert Decimal(aapl_token['value']) == Decimal('250')

    # BRK.B + BRK-B merged, BRK.A separate
    assert assets_by_key['stock:US:USD:BRK-B']['row_count'] == 2
    assert Decimal(assets_by_key['stock:US:USD:BRK-B']['value']) == Decimal('800')
    assert assets_by_key['stock:US:USD:BRK-A']['row_count'] == 1

    # HK 0700 + 0700.HK merged
    hk_700 = assets_by_key['stock:HK:HKD:0700.HK']
    assert hk_700['row_count'] == 2 and hk_700['symbol'] == '0700.HK'
    assert Decimal(hk_700['value']) == Decimal('4500')
    assert Decimal(hk_700['quantity']) == Decimal('15')

    # CN fund 000001 merged; CN_SZ stock 000001 and fund 000002 separate
    cn_fund = assets_by_key['fund:FUND_CN:CNY:000001']
    assert cn_fund['row_count'] == 2 and Decimal(cn_fund['value']) == Decimal('8000')
    assert assets_by_key['stock:CN_SZ:CNY:000001.SZ']['row_count'] == 1
    assert assets_by_key['fund:FUND_CN:CNY:000002']['row_count'] == 1

    # US fund share classes separate
    assert assets_by_key['fund:US:USD:VFIAX']['row_count'] == 1
    assert assets_by_key['fund:US:USD:VFINX']['row_count'] == 1

    # SOL USDT spot merged; SOL USD and SOL-USDT-SWAP separate
    sol_usdt = assets_by_key['crypto:CRYPTO:USDT:SOL']
    assert sol_usdt['row_count'] == 2 and Decimal(sol_usdt['value']) == Decimal('750')
    assert assets_by_key['crypto:CRYPTO:USD:SOL']['row_count'] == 1
    assert any(a['symbol'] == 'SOL-USDT-SWAP' and not a['confirmed'] and a['row_count'] == 1 for a in view['assets'])

    # Ambiguous unconfirmed AMBIG kept as 2 separate standalone rows
    ambig_assets = [a for a in view['assets'] if a['symbol'] == 'AMBIG']
    assert len(ambig_assets) == 2
    assert all(not a['confirmed'] and a['row_count'] == 1 for a in ambig_assets)

    # Currencies strictly separated in summary groups
    groups = {g['currency']: g for g in view['groups']}
    assert set(groups.keys()) == {'CNY', 'HKD', 'USD', 'USDT'}
    assert Decimal(groups['CNY']['market_value']) == Decimal('18000')
    assert groups['CNY']['asset_count'] == 3 and groups['CNY']['count'] == 4
    assert Decimal(groups['HKD']['market_value']) == Decimal('4500')
    assert groups['HKD']['asset_count'] == 1 and groups['HKD']['count'] == 2


def test_aggregation_conflict_dedup_and_incomplete_rows_math(client):
    from app.db import Instrument, Session

    # 1. Create manual snapshots BEFORE ledger commit so 'test' AAA enters unresolved conflict (needs_choice=True)
    assert batch(
        client,
        holding(
            account_id='test', symbol='AAA', value='130', cost='100', quantity='1',
            asset_type='stock', market='US',
        ),
        holding(
            account_id=None, currency='USD', symbol='AAA', value='220', cost='200', quantity='2',
            asset_type='stock', market='US',
        ),
    ).status_code == 200

    # Commit ledger position AAA on 'test' (USD): buy 1 @ 100, quote @ 110 -> value=110, cost=100, pnl=10
    bid = upload(client, [deposit(), row()])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert client.post(
        '/api/quotes',
        json={'symbol': 'AAA', 'currency': 'USD', 'price': '110', 'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA'},
    ).status_code == 200
    with Session.begin() as s:
        s.add(Instrument(
            account_id='test', symbol='AAA', currency='USD',
            asset_type='stock', market='US', provider_symbol='AAA', enabled=0,
        ))

    view_ledger = current(client)
    aaa = next(a for a in view_ledger['assets'] if a['key'] == 'stock:US:USD:AAA')
    assert aaa['row_count'] == 2
    assert Decimal(aaa['value']) == Decimal('330')  # 110 (ledger) + 220 (source-free), summed ONCE
    assert Decimal(aaa['cost']) == Decimal('300')
    assert Decimal(aaa['quantity']) == Decimal('3')
    assert Decimal(aaa['profit']) == Decimal('30')
    assert Decimal(aaa['return']) == Decimal('0.1')
    assert aaa['conflict_count'] == 1 and aaa['needs_choice'] is True and aaa['needs_choice_count'] == 1
    ledger_row = next(r for r in aaa['rows'] if r['source'] == 'ledger')
    assert ledger_row['quote_source'] == '手工：QA' and Decimal(ledger_row['quote_price']) == Decimal('110')

    # Switch 'test' AAA conflict to manual -> effective value becomes 130 + 220 = 350, needs_choice=False
    aaa_manual = next(m for m in view_ledger['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert batch(
        client,
        holding(
            account_id='test', symbol='AAA', value='130', cost='100', quantity='1',
            asset_type='stock', market='US', expected_id=aaa_manual['id'], source_choice='manual',
        ),
    ).status_code == 200
    aaa_after = next(a for a in current(client)['assets'] if a['key'] == 'stock:US:USD:AAA')
    assert Decimal(aaa_after['value']) == Decimal('350')
    assert Decimal(aaa_after['profit']) == Decimal('50')
    assert aaa_after['needs_choice'] is False and aaa_after['conflict_count'] == 1

    # 2. Incomplete cost / quantity / compatible vs mixed vs unspecified profit_kind
    other_usd = client.post('/api/accounts', json={'name': 'USD-2', 'platform': 'moomoo', 'currency': 'USD'}).json()['id']
    assert batch(
        client,
        # MSFT: complete cost on row 1, missing cost & quantity on row 2, both profit_kind='holding'
        holding(account_id=other_usd, symbol='MSFT', value='500', cost='400', quantity='5', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='MSFT', value='300', profit='20', profit_kind='holding', asset_type='stock', market='US'),
        # NVDA: mixed profit kinds ('holding' vs 'cumulative') -> profit must be None, profit_kind='mixed'
        holding(account_id=other_usd, symbol='NVDA', value='500', profit='50', profit_kind='holding', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='NVDA', value='300', profit='40', profit_kind='cumulative', asset_type='stock', market='US'),
        # AMD: both 'unspecified' without cost -> must NOT sum unspecified profit kinds
        holding(account_id=other_usd, symbol='AMD', value='200', profit='10', profit_kind='unspecified', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='AMD', value='100', profit='5', profit_kind='unspecified', asset_type='stock', market='US'),
    ).status_code == 200

    assets_map = {a['key']: a for a in current(client)['assets']}

    msft = assets_map['stock:US:USD:MSFT']
    assert Decimal(msft['value']) == Decimal('800')
    assert Decimal(msft['cost']) == Decimal('680') and msft['cost_is_estimated'] is True
    assert msft['quantity'] is None
    assert Decimal(msft['profit']) == Decimal('120') and msft['profit_kind'] == 'holding'
    assert msft['return'] is not None and abs(Decimal(msft['return']) - Decimal('120') / Decimal('680')) < Decimal('0.0001')

    nvda = assets_map['stock:US:USD:NVDA']
    assert Decimal(nvda['value']) == Decimal('800')
    assert nvda['cost'] is None and nvda['profit'] is None and nvda['return'] is None and nvda['profit_kind'] == 'mixed'

    amd = assets_map['stock:US:USD:AMD']
    assert Decimal(amd['value']) == Decimal('300')
    assert amd['cost'] is None and amd['profit'] is None and amd['return'] is None and amd['profit_kind'] == 'unspecified'

    # 3. Missing quote on a ledger row + priced manual row in same confirmed instrument -> value=None, value_complete=False
    bid_tsla = upload(client, [row(id='buy-tsla', symbol='TSLA', q='1', p='100')], filename='tsla.csv')
    assert client.post(f'/api/batches/{bid_tsla}/commit', json={'version': 1}).status_code == 200
    with Session.begin() as s:
        s.add(Instrument(
            account_id='test', symbol='TSLA', currency='USD',
            asset_type='stock', market='US', provider_symbol='TSLA', enabled=0,
        ))
    assert batch(
        client,
        holding(account_id=None, currency='USD', symbol='TSLA', value='400', cost='300', quantity='1', asset_type='stock', market='US'),
    ).status_code == 200
    tsla = next(a for a in current(client)['assets'] if a['key'] == 'stock:US:USD:TSLA')
    assert tsla['row_count'] == 2
    assert tsla['value'] is None and tsla['value_complete'] is False
    assert Decimal(tsla['known_value']) == Decimal('400')
    assert tsla['profit'] is None and tsla['return'] is None
    assert Decimal(tsla['cost']) == Decimal('400') and Decimal(tsla['quantity']) == Decimal('2')


def test_source_free_distinct_same_symbol_coexist_edit_history_links_and_short_update_guards(client):
    accounts_before = client.get('/api/accounts').json()

    # 1. Exact review scenario: source-free USD AAPL stock (US) + source-free USD AAPL crypto token (market_symbol=AAPLX)
    res = batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='AAPL', value='1000', cost='800', quantity='5',
            asset_type='stock', market='US',
        ),
        holding(
            account_id=None, currency='USD', symbol='AAPL', value='250', cost='200', quantity='1',
            asset_type='crypto', market='CRYPTO', market_symbol='AAPLX',
        ),
    )
    assert res.status_code == 200 and res.json() == {'saved': 2, 'replayed': False}
    assert client.get('/api/accounts').json() == accounts_before

    view = current(client)
    aapl_rows = [p for p in view['positions'] if p['symbol'] == 'AAPL']
    assert len(aapl_rows) == 2
    stock_row = next(p for p in aapl_rows if p['asset_type'] == 'stock')
    token_row = next(p for p in aapl_rows if p['asset_type'] == 'crypto')
    assert stock_row['account_id'] != token_row['account_id']
    assert stock_row['has_source'] is False and stock_row['platform'] is None and stock_row['account_name'] is None
    assert token_row['has_source'] is False and token_row['platform'] is None and token_row['account_name'] is None

    # Must NOT merge into one asset
    aapl_assets = [a for a in view['assets'] if a['symbol'] == 'AAPL']
    assert len(aapl_assets) == 2
    assert any(a['key'] == 'stock:US:USD:AAPL' and a['confirmed'] is True for a in aapl_assets)
    assert any(a['asset_type'] == 'crypto' and a['confirmed'] is False for a in aapl_assets)

    # Independent custom holding links per source-free slot; ambiguous account_id=None link call is rejected with 422
    ambiguous_link = client.put(
        '/api/holding-links',
        json={'account_id': None, 'currency': 'USD', 'symbol': 'AAPL', 'url': 'https://example.com/aapl'},
    )
    assert ambiguous_link.status_code == 422
    stock_url = 'https://finance.yahoo.com/quote/AAPL'
    token_url = 'https://example.com/token/AAPLX'
    assert client.put(
        '/api/holding-links', json={'account_id': stock_row['account_id'], 'symbol': 'AAPL', 'url': stock_url}
    ).json() == {'market_url': stock_url}
    assert client.put(
        '/api/holding-links', json={'account_id': token_row['account_id'], 'symbol': 'AAPL', 'url': token_url}
    ).json() == {'market_url': token_url}

    # Edit token row reusing its existing ID (even when changing market_symbol) -> preserves history and link!
    token_edit = batch(
        client,
        holding(
            account_id=token_row['account_id'], currency='USD', symbol='AAPL', value='280', cost='200', quantity='1',
            asset_type='crypto', market='CRYPTO', market_symbol='AAPLX-USD', expected_id=token_row['manual_id'],
        ),
    )
    assert token_edit.status_code == 200
    token_history = client.get(f"/api/manual-holdings/{token_row['account_id']}/AAPL/history").json()
    stock_history = client.get(f"/api/manual-holdings/{stock_row['account_id']}/AAPL/history").json()
    assert [Decimal(h['value']) for h in token_history] == [Decimal('280'), Decimal('250')]
    assert [Decimal(h['value']) for h in stock_history] == [Decimal('1000')]
    assert all(h['platform'] is None and h['account_name'] is None for h in token_history)

    view2 = current(client)
    assert next(p['market_url'] for p in view2['positions'] if p['account_id'] == stock_row['account_id']) == stock_url
    assert next(p['market_url'] for p in view2['positions'] if p['account_id'] == token_row['account_id']) == token_url

    # True duplicates & version conflicts still guarded
    assert batch(
        client,
        holding(account_id=None, currency='USD', symbol='AAPL', value='1100', asset_type='stock', market='US'),
    ).status_code == 409
    assert batch(
        client,
        holding(account_id=None, currency='USD', symbol='GOOG', value='100', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='GOOG', value='200', asset_type='stock', market='US'),
    ).status_code == 422
    # Editing token slot to collide with active stock slot's discriminator -> 422
    collide_edit = batch(
        client,
        holding(
            account_id=token_row['account_id'], currency='USD', symbol='AAPL', value='280',
            asset_type='stock', market='US', market_symbol='', expected_id=token_history[0]['id'],
        ),
    )
    assert collide_edit.status_code == 422

    # Short unclassified update when 2 active source-free AAPL rows exist -> blocked with 422
    ambig_short = batch(client, holding(account_id=None, currency='USD', symbol='AAPL', value='300'))
    assert ambig_short.status_code == 422
    assert ambig_short.json()['detail']['issues'][0]['field'] == 'symbol'

    # 2. Follow-up scenario: save source-free USD QATYPED (stock, US, value=12), then send short update value=14
    assert batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='QATYPED', value='12',
            asset_type='stock', market='US',
        ),
    ).status_code == 200
    qatyped_before = next(p for p in current(client)['positions'] if p['symbol'] == 'QATYPED')

    # Unclassified short POST without expected_id MUST NOT silently create a 2nd row (total must stay 12, not 26!)
    blind_short = batch(client, holding(account_id=None, currency='USD', symbol='QATYPED', value='14'))
    assert blind_short.status_code == 409
    assert blind_short.json()['detail']['issues'][0]['field'] == 'expected_id'
    assert [Decimal(p['value']) for p in current(client)['positions'] if p['symbol'] == 'QATYPED'] == [Decimal('12')]

    # Explicit unassigned:USD slot trying to add a second unclassified QATYPED row over active typed one -> 422
    sneaky_short = batch(client, holding(account_id='unassigned:USD', currency='USD', symbol='QATYPED', value='14'))
    assert sneaky_short.status_code == 422

    # Preserving existing row ID + metadata (as batch-paste enrichment does) updates cleanly from 12 to 14
    proper_update = batch(
        client,
        holding(
            account_id=qatyped_before['account_id'], currency='USD', symbol='QATYPED', value='14',
            asset_type='stock', market='US', expected_id=qatyped_before['manual_id'],
        ),
    )
    assert proper_update.status_code == 200
    qatyped_after = [p for p in current(client)['positions'] if p['symbol'] == 'QATYPED']
    assert len(qatyped_after) == 1
    assert Decimal(qatyped_after[0]['value']) == Decimal('14')
    assert qatyped_after[0]['asset_type'] == 'stock' and qatyped_after[0]['market'] == 'US'
    qa_hist = client.get(f"/api/manual-holdings/{qatyped_before['account_id']}/QATYPED/history").json()
    assert [Decimal(h['value']) for h in qa_hist] == [Decimal('14'), Decimal('12')]


def test_crypto_grouping_only_aggregates_recognized_assets_and_keeps_uncertain_tokens_separate(client):
    okx = client.post('/api/accounts', json={'name': 'OKX · USDT', 'platform': 'OKX', 'currency': 'USDT'}).json()['id']
    other_usdt = client.post('/api/accounts', json={'name': 'Other · USDT', 'platform': 'Other', 'currency': 'USDT'}).json()['id']

    assert batch(
        client,
        # Recognized spot BTC & SOL across two sources -> aggregate
        holding(account_id=okx, symbol='BTC', value='5000', cost='4000', quantity='0.05', asset_type='crypto', market='CRYPTO', market_symbol='BTC-USDT'),
        holding(account_id=None, currency='USDT', symbol='BTC', value='5000', cost='4500', quantity='0.05', asset_type='crypto', market='CRYPTO'),
        # Uncertain arbitrary shared crypto ticker NEIRO across two sources (even with matching pair format) -> MUST stay separate
        holding(account_id=okx, symbol='NEIRO', value='100', asset_type='crypto', market='CRYPTO', market_symbol='NEIRO-USDT'),
        holding(account_id=other_usdt, symbol='NEIRO', value='200', asset_type='crypto', market='CRYPTO', market_symbol='NEIRO-USDT'),
        # Uncertain tokenized equity ticker AAPLX across two sources -> MUST stay separate
        holding(account_id=okx, symbol='AAPLX', value='300', asset_type='crypto', market='CRYPTO'),
        holding(account_id=None, currency='USDT', symbol='AAPLX', value='400', asset_type='crypto', market='CRYPTO'),
    ).status_code == 200

    view = current(client)
    btc = next(a for a in view['assets'] if a['symbol'] == 'BTC')
    assert btc['confirmed'] is True and btc['row_count'] == 2
    assert Decimal(btc['value']) == Decimal('10000')
    assert Decimal(btc['cost']) == Decimal('8500')
    assert Decimal(btc['quantity']) == Decimal('0.1')

    neiro_assets = [a for a in view['assets'] if a['symbol'] == 'NEIRO']
    assert len(neiro_assets) == 2
    assert all(not a['confirmed'] and a['row_count'] == 1 for a in neiro_assets)

    aaplx_assets = [a for a in view['assets'] if a['symbol'] == 'AAPLX']
    assert len(aaplx_assets) == 2
    assert all(not a['confirmed'] and a['row_count'] == 1 for a in aaplx_assets)


def test_manual_clear_restore_and_permanent_delete_protections(client):
    hk_acc = client.post('/api/accounts', json={'name': 'moomoo · HKD', 'platform': 'moomoo', 'currency': 'HKD'}).json()['id']

    # Create multiple holdings in the SAME batch, including same symbol across currencies, accounts, and source-free slots
    assert batch(
        client,
        holding(account_id='test', symbol='AAA', value='120', cost='100', asset_type='stock', market='US'),
        holding(account_id='test', symbol='BBB', value='250', asset_type='stock', market='US'),
        holding(account_id=hk_acc, symbol='AAA', value='500', asset_type='stock', market='HK'),
        holding(account_id=None, currency='CNY', symbol='AAA', value='800', asset_type='fund', market='FUND_CN'),
        holding(account_id=None, currency='USD', symbol='AAA', value='300', asset_type='stock', market='US'),
        holding(account_id=None, currency='USD', symbol='AAA', value='90', asset_type='crypto', market='CRYPTO', market_symbol='AAAX'),
    ).status_code == 200

    # Add a custom link on test/AAA and create a second version so history has multiple snapshots
    assert client.put('/api/holding-links', json={
        'account_id': 'test', 'symbol': 'AAA', 'url': 'https://finance.yahoo.com/quote/AAA',
    }).status_code == 200
    v1 = next(m for m in current(client)['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert batch(client, holding(account_id='test', symbol='AAA', value='135', cost='100', asset_type='stock', market='US', expected_id=v1['id'])).status_code == 200
    v2 = client.get('/api/manual-holdings/test/AAA/history').json()[0]

    # Clear (清仓, archived=True) moves it out of active portfolio & insights while retaining history
    assert batch(client, holding(account_id='test', symbol='AAA', value='135', cost='100', asset_type='stock', market='US', expected_id=v2['id'], archived=True)).status_code == 200
    d_cleared = client.get('/api/dashboard/all').json()
    assert not any(p['account_id'] == 'test' and p['symbol'] == 'AAA' for p in d_cleared['holding_view']['positions'])
    cleared_item = next(m for m in d_cleared['holding_view']['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert cleared_item['archived'] is True

    # Clearing an already-cleared holding fails with 422
    already_cleared = batch(client, holding(account_id='test', symbol='AAA', value='135', expected_id=cleared_item['id'], archived=True))
    assert already_cleared.status_code == 422

    # Restore from cleared state succeeds and returns to portfolio & insights
    assert batch(client, holding(account_id='test', symbol='AAA', value='140', cost='100', asset_type='stock', market='US', expected_id=cleared_item['id'], archived=False)).status_code == 200
    restored = next(m for m in current(client)['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert restored['archived'] is False
    assert any(p['account_id'] == 'test' and p['symbol'] == 'AAA' for p in current(client)['positions'])

    # Clear again so we verify permanent delete works on ALREADY-CLEARED (已清仓) manual positions too
    assert batch(client, holding(account_id='test', symbol='AAA', value='140', cost='100', asset_type='stock', market='US', expected_id=restored['id'], archived=True)).status_code == 200
    latest_cleared = client.get('/api/manual-holdings/test/AAA/history').json()[0]
    assert len(client.get('/api/manual-holdings/test/AAA/history').json()) == 5

    # Accidental-delete & concurrency guards: stale expected_id -> 409, unknown account -> 404
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': 'test', 'symbol': 'AAA', 'expected_id': v1['id'],
    }).status_code == 409
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': 'nonexistent', 'symbol': 'AAA', 'expected_id': latest_cleared['id'],
    }).status_code == 404

    # Atomic permanent delete with idempotency key deletes ALL 5 versions so older snapshots NEVER resurface
    del_req = str(uuid4())
    del_payload = {'account_id': 'test', 'symbol': 'AAA', 'expected_id': latest_cleared['id'], 'request_id': del_req}
    r_del = client.post('/api/manual-holdings/delete', json=del_payload)
    assert r_del.status_code == 200, r_del.text
    assert r_del.json() == {'deleted': 5, 'replayed': False}

    # Replaying exact same request_id returns idempotent replay; mismatched payload returns 409
    r_replay = client.post('/api/manual-holdings/delete', json=del_payload)
    assert r_replay.status_code == 200 and r_replay.json() == {'deleted': 5, 'replayed': True}
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': 'test', 'symbol': 'BBB', 'expected_id': latest_cleared['id'], 'request_id': del_req,
    }).status_code == 409

    # Subsequent delete without request_id returns 409 (already deleted)
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': 'test', 'symbol': 'AAA', 'expected_id': latest_cleared['id'],
    }).status_code == 409

    # History is completely empty; no old snapshot resurfaced; manual-only link cleaned up
    assert client.get('/api/manual-holdings/test/AAA/history').json() == []
    view_after = current(client)
    assert not any(m['account_id'] == 'test' and m['symbol'] == 'AAA' for m in view_after['manual_items'])
    assert not any(p['account_id'] == 'test' and p['symbol'] == 'AAA' for p in view_after['positions'])

    # All protected positions remain intact: same-batch BBB, HKD AAA, CNY AAA, USD stock AAA, USD crypto AAA (AAAX)
    remaining_pairs = {(m['account_id'], m['symbol'], m['currency'], m['asset_type']) for m in view_after['manual_items']}
    assert ('test', 'BBB', 'USD', 'stock') in remaining_pairs
    assert (hk_acc, 'AAA', 'HKD', 'stock') in remaining_pairs
    assert any(m['symbol'] == 'AAA' and m['currency'] == 'CNY' and not m['has_source'] for m in view_after['manual_items'])
    sf_usd_stock = next(m for m in view_after['manual_items'] if not m['has_source'] and m['currency'] == 'USD' and m['asset_type'] == 'stock')
    sf_usd_crypto = next(m for m in view_after['manual_items'] if not m['has_source'] and m['currency'] == 'USD' and m['asset_type'] == 'crypto')

    # Deleting an ACTIVE source-free slot (USD stock AAA) must NOT affect coexisting USD crypto AAA (AAAX) or CNY AAA
    r_del_sf = client.post('/api/manual-holdings/delete', json={
        'account_id': sf_usd_stock['account_id'], 'symbol': 'AAA', 'expected_id': sf_usd_stock['id'],
    })
    assert r_del_sf.status_code == 200 and r_del_sf.json() == {'deleted': 1, 'replayed': False}
    assert client.get(f"/api/manual-holdings/{sf_usd_stock['account_id']}/AAA/history").json() == []
    final_items = current(client)['manual_items']
    assert any(m['id'] == sf_usd_crypto['id'] and m['market_symbol'] == 'AAAX' for m in final_items)
    assert any(m['symbol'] == 'AAA' and m['currency'] == 'CNY' and not m['has_source'] for m in final_items)
    assert any(m['account_id'] == 'test' and m['symbol'] == 'BBB' for m in final_items)


def test_delete_manual_override_protects_same_source_ledger_and_link(client):
    bid = upload(client, [deposit(), row()])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert client.post('/api/quotes', json={
        'symbol': 'AAA', 'currency': 'USD', 'price': '110',
        'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA',
    }).status_code == 200
    assert client.put('/api/holding-links', json={
        'account_id': 'test', 'symbol': 'AAA', 'url': 'https://finance.yahoo.com/quote/AAA',
    }).status_code == 200

    # Add 2 versions of manual override on top of same-source ledger AAA
    assert batch(client, holding(account_id='test', symbol='AAA', value='150', source_choice='manual')).status_code == 200
    m1 = current(client)['manual_items'][0]
    assert batch(client, holding(account_id='test', symbol='AAA', value='160', source_choice='manual', expected_id=m1['id'])).status_code == 200
    m2 = current(client)['manual_items'][0]

    # Permanently delete manual override -> deletes both manual versions, preserves ledger + link!
    r = client.post('/api/manual-holdings/delete', json={
        'account_id': 'test', 'symbol': 'AAA', 'expected_id': m2['id'],
    })
    assert r.status_code == 200 and r.json() == {'deleted': 2, 'replayed': False}
    assert client.get('/api/manual-holdings/test/AAA/history').json() == []

    d = client.get('/api/dashboard/all').json()
    assert d['event_count'] == 2
    assert Decimal(d['cash']) == Decimal('900')
    assert Decimal(d['positions'][0]['value']) == Decimal('110')
    hv = d['holding_view']
    assert hv['manual_items'] == []
    assert len(hv['positions']) == 1
    pos = hv['positions'][0]
    assert pos['source'] == 'ledger' and pos['conflict'] is False and pos['needs_choice'] is False
    assert Decimal(pos['value']) == Decimal('110')
    assert pos['market_url'] == 'https://finance.yahoo.com/quote/AAA'


def test_ledger_exclude_restore_preserves_ledger_reports_and_handles_overlap_and_multisource(client):
    bid = upload(client, [deposit(), row()])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert client.post('/api/quotes', json={
        'account_id': 'test', 'symbol': 'AAA', 'currency': 'USD', 'price': '110',
        'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA',
    }).status_code == 200
    inst_id = client.get('/api/instruments').json()[0]['id']
    assert client.put(f'/api/instruments/{inst_id}', json={
        'asset_type': 'stock', 'market': 'US', 'provider_symbol': 'AAA', 'enabled': False,
    }).status_code == 200
    assert client.post('/api/quotes', json={
        'account_id': 'test', 'symbol': 'AAA', 'currency': 'USD', 'price': '110',
        'as_of': '2026-10-23T13:00:00+08:00', 'source': 'QA',
    }).status_code == 200

    baseline = client.get('/api/dashboard/all').json()
    assert Decimal(baseline['cash']) == Decimal('900')
    assert Decimal(baseline['known_value']) == Decimal('1010')
    assert Decimal(baseline['unrealized']) == Decimal('10')

    # Exclude ledger (test, AAA) from portfolio
    r_exc = client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': True})
    assert r_exc.status_code == 200 and r_exc.json() == {'excluded': True, 'already': False}
    # Idempotent repeat exclude
    r_exc2 = client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': True})
    assert r_exc2.status_code == 200 and r_exc2.json() == {'excluded': True, 'already': True}
    # Guard unknown account or non-held symbol
    assert client.post('/api/ledger-holdings/exclude', json={'account_id': 'missing', 'symbol': 'AAA', 'excluded': True}).status_code == 404
    assert client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'NOPE', 'excluded': True}).status_code == 404

    after_exc = client.get('/api/dashboard/all').json()
    hv = after_exc['holding_view']
    # Portfolio, overview effective groups, and portfolio_insights exclude (test, AAA) while keeping ledger cash = 900
    assert hv['positions'] == []
    assert hv['assets'] == []
    usd_group = next(g for g in hv['groups'] if g['currency'] == 'USD')
    assert Decimal(usd_group['cash']) == Decimal('900')
    assert Decimal(usd_group['market_value']) == Decimal('0')
    assert Decimal(usd_group['total_value']) == Decimal('900')
    assert len(hv['excluded_ledger_items']) == 1
    assert hv['excluded_ledger_items'][0]['account_id'] == 'test'
    assert hv['excluded_ledger_items'][0]['symbol'] == 'AAA'
    assert hv['excluded_ledger_items'][0]['has_manual_override'] is False
    assert hv['excluded_ledger_items'][0]['excluded_at']

    usd_ins = next(c for c in after_exc['portfolio_insights']['currencies'] if c['currency'] == 'USD')
    assert Decimal(usd_ins['cash']) == Decimal('900')
    assert Decimal(usd_ins['valued_market_value']) == Decimal('0')
    assert usd_ins['total_asset_count'] == 0

    # Ledger cash, trades, 账本复盘 metrics, and frozen reports are COMPLETELY UNCHANGED
    assert after_exc['event_count'] == baseline['event_count']
    assert after_exc['cash'] == baseline['cash']
    assert after_exc['known_value'] == baseline['known_value']
    assert after_exc['unrealized'] == baseline['unrealized']
    assert after_exc['attribution'] == baseline['attribution']
    assert len(after_exc['positions']) == 1 and after_exc['positions'][0]['symbol'] == 'AAA'
    rid = client.post('/api/reports/all').json()['id']
    report_text = client.get(f'/api/reports/{rid}/download').text
    assert 'AAA' in report_text and '900' in report_text and '1010' in report_text

    # Restore ledger (test, AAA) back to portfolio
    r_res = client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': False})
    assert r_res.status_code == 200 and r_res.json() == {'excluded': False, 'already': False}
    r_res2 = client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': False})
    assert r_res2.status_code == 200 and r_res2.json() == {'excluded': False, 'already': True}
    after_res = client.get('/api/dashboard/all').json()
    assert len(after_res['holding_view']['positions']) == 1
    assert after_res['holding_view']['excluded_ledger_items'] == []
    assert Decimal(after_res['holding_view']['groups'][0]['total_value']) == Decimal('1010')

    # Overlap + multi-source aggregation: add source-free manual AAA (200) AND same-source override (test, AAA, 150)
    assert batch(
        client,
        holding(account_id=None, currency='USD', symbol='AAA', value='200', asset_type='stock', market='US'),
        holding(account_id='test', symbol='AAA', value='150', asset_type='stock', market='US', source_choice='manual'),
    ).status_code == 200
    both_view = current(client)
    assert len(both_view['assets']) == 1 and both_view['assets'][0]['row_count'] == 2
    assert Decimal(both_view['assets'][0]['value']) == Decimal('350')

    # Exclude ledger (test, AAA): manual override stays active without conflict, source-free AAA stays intact
    assert client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': True}).status_code == 200
    ov_view = current(client)
    assert len(ov_view['excluded_ledger_items']) == 1
    assert ov_view['excluded_ledger_items'][0]['has_manual_override'] is True
    test_row = next(p for p in ov_view['positions'] if p['account_id'] == 'test')
    assert test_row['source'] == 'manual' and test_row['conflict'] is False and test_row['needs_choice'] is False
    assert Decimal(ov_view['assets'][0]['value']) == Decimal('350')

    # Updating the manual (test, AAA) while its ledger twin is excluded requires NO source_choice
    m_test = next(m for m in ov_view['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert batch(client, holding(
        account_id='test', symbol='AAA', value='160', asset_type='stock', market='US', expected_id=m_test['id'],
    )).status_code == 200
    assert Decimal(current(client)['assets'][0]['value']) == Decimal('360')

    # Clearing manual (test, AAA) leaves only the source-free manual AAA (200, row_count == 1)
    m_test2 = next(m for m in current(client)['manual_items'] if m['account_id'] == 'test' and m['symbol'] == 'AAA')
    assert batch(client, holding(
        account_id='test', symbol='AAA', value='160', asset_type='stock', market='US', expected_id=m_test2['id'], archived=True,
    )).status_code == 200
    one_left = current(client)
    assert len(one_left['assets']) == 1 and one_left['assets'][0]['row_count'] == 1
    assert Decimal(one_left['assets'][0]['value']) == Decimal('200')

    # Restoring ledger (test, AAA) rejoins source-free AAA (200 + 110 = 310, row_count == 2)
    assert client.post('/api/ledger-holdings/exclude', json={'account_id': 'test', 'symbol': 'AAA', 'excluded': False}).status_code == 200
    rejoined = current(client)
    assert len(rejoined['assets']) == 1 and rejoined['assets'][0]['row_count'] == 2
    assert Decimal(rejoined['assets'][0]['value']) == Decimal('310')


def test_owner_isolation_for_manual_delete_and_ledger_exclude(client, monkeypatch):
    # Owner A creates account, ledger position, manual override, and source-free holding
    monkeypatch.setenv('LOCAL_OWNER', 'owner-alpha')
    acc_a = client.post('/api/accounts', json={'name': 'Alpha USD', 'platform': 'moomoo', 'currency': 'USD'}).json()['id']
    # Import ledger into acc_a
    import csv, io
    from app.domain import FIELDS
    from app.worker import run_once
    buf = io.StringIO()
    w = csv.DictWriter(buf, FIELDS, extrasaction='ignore')
    w.writeheader()
    w.writerows([deposit(), row()])
    r_imp = client.post(f'/api/import/{acc_a}', files={'file': ('a.csv', buf.getvalue(), 'text/csv')})
    assert r_imp.status_code == 200
    run_once()
    assert client.post(f"/api/batches/{r_imp.json()['id']}/commit", json={'version': 1}).status_code == 200

    assert batch(
        client,
        holding(account_id=acc_a, symbol='AAA', value='150', source_choice='manual'),
        holding(account_id=None, currency='USD', symbol='AAPL', value='500', asset_type='stock', market='US'),
    ).status_code == 200
    alpha_items = current(client)['manual_items']
    alpha_acc_manual = next(m for m in alpha_items if m['account_id'] == acc_a)
    alpha_sf_manual = next(m for m in alpha_items if not m['has_source'] and m['symbol'] == 'AAPL')

    # Switch to Owner B
    monkeypatch.setenv('LOCAL_OWNER', 'owner-beta')
    assert batch(client, holding(account_id=None, currency='USD', symbol='AAPL', value='999', asset_type='stock', market='US')).status_code == 200
    beta_sf_manual = next(m for m in current(client)['manual_items'] if m['symbol'] == 'AAPL')

    # Owner B CANNOT delete Owner A's account manual holding or source-free manual holding, nor exclude Owner A's ledger
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': acc_a, 'symbol': 'AAA', 'expected_id': alpha_acc_manual['id'],
    }).status_code == 404
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': alpha_sf_manual['account_id'], 'symbol': 'AAPL', 'expected_id': alpha_sf_manual['id'],
    }).status_code == 409
    assert client.post('/api/ledger-holdings/exclude', json={
        'account_id': acc_a, 'symbol': 'AAA', 'excluded': True,
    }).status_code == 404

    # Owner B deleting its own AAPL succeeds without touching Owner A
    assert client.post('/api/manual-holdings/delete', json={
        'account_id': beta_sf_manual['account_id'], 'symbol': 'AAPL', 'expected_id': beta_sf_manual['id'],
    }).status_code == 200

    # Switch back to Owner A: everything intact; Owner A's ledger exclusion is invisible to Owner B
    monkeypatch.setenv('LOCAL_OWNER', 'owner-alpha')
    alpha_view = current(client)
    assert {m['id'] for m in alpha_view['manual_items']} == {alpha_acc_manual['id'], alpha_sf_manual['id']}
    assert client.post('/api/ledger-holdings/exclude', json={'account_id': acc_a, 'symbol': 'AAA', 'excluded': True}).status_code == 200
    assert len(current(client)['excluded_ledger_items']) == 1

    monkeypatch.setenv('LOCAL_OWNER', 'owner-beta')
    assert current(client)['excluded_ledger_items'] == []
    assert current(client)['manual_items'] == []


def test_amzn_legacy_unit_cost_conflict_holding_priority_and_save_guards(client):
    from datetime import datetime, timezone
    from app.db import ManualSnapshot, Session
    from app.manual_holdings import unassigned_account_id

    # Simulate legacy conflicting AMZN record saved before validation: unit cost 200.00 entered into total cost
    amzn_aid = unassigned_account_id('USD', 'stock:US:USD:AMZN')
    with Session.begin() as s:
        s.add(ManualSnapshot(
            owner_id='legacy',
            account_id=amzn_aid,
            symbol='AMZN',
            value=Decimal('49.00'),
            cost=Decimal('200.00'),
            quantity=Decimal('0.25'),
            profit=Decimal('-1.00'),
            profit_kind='holding',
            asset_type='stock',
            market='US',
            market_symbol='',
            note='legacy unit cost mistake',
            source_choice=None,
            archived=False,
            as_of=datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc),
        ))

    dash = client.get('/api/dashboard/all').json()
    hv = dash['holding_view']
    pos = next(p for p in hv['positions'] if p['symbol'] == 'AMZN')
    asset = next(a for a in hv['assets'] if a['symbol'] == 'AMZN')
    raw_item = next(m for m in hv['manual_items'] if m['symbol'] == 'AMZN')
    hist = client.get(f'/api/manual-holdings/{amzn_aid}/AMZN/history').json()

    # Explicit holding P&L (-1.00) takes priority over conflicting entered cost (200.00) -> total cost 50.00, avg ~200.00
    assert Decimal(pos['profit']) == Decimal('-1.00') and pos['profit_kind'] == 'holding'
    assert Decimal(pos['cost']) == Decimal('50.00')
    assert pos['cost_is_estimated'] is True and pos['cost_source'] == 'derived_from_holding_profit'
    assert Decimal(pos['entered_cost']) == Decimal('200.00')
    assert pos['cost_conflict'] is True and pos['cost_conflict_kind'] == 'unit_cost_suspected'
    assert '单位成本' in (pos['cost_conflict_message'] or '')
    assert abs(Decimal(pos['avg_cost']) - Decimal('200.00')) < Decimal('0.001')
    assert Decimal(pos['quantity']) == Decimal('0.25') and pos['quantity_is_estimated'] is False
    assert abs(Decimal(pos['return']) - (Decimal('-1.00') / Decimal('50.00'))) < Decimal('0.0001')

    # Aggregated asset & portfolio_insights are unified; raw manual history is NEVER overwritten
    assert Decimal(asset['cost']) == Decimal('50.00') and asset['has_cost_conflict'] is True
    assert Decimal(raw_item['cost']) == Decimal('200.00')
    assert Decimal(hist[0]['cost']) == Decimal('200.00')

    usd_ins = next(c for c in dash['portfolio_insights']['currencies'] if c['currency'] == 'USD')
    assert Decimal(usd_ins['known_holding_pnl']) == Decimal('-1.00')
    assert any(g['kind'] == 'cost_conflict' for g in usd_ins['data_gaps'])

    # Save-time guards block obvious contradictions (unit cost in total cost, or holding profit > value)
    bad_save = batch(
        client,
        holding(
            account_id=amzn_aid, currency='USD', symbol='AMZN', value='49.00',
            cost='200.00', quantity='0.25', profit='-1.00', profit_kind='holding',
            asset_type='stock', market='US', expected_id=raw_item['id'],
        ),
    )
    assert bad_save.status_code == 422
    assert bad_save.json()['detail']['issues'][0]['field'] == 'cost'
    assert '单位成本' in bad_save.json()['detail']['issues'][0]['message']

    neg_cost = batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='BADP', value='100',
            profit='150', profit_kind='holding', asset_type='stock', market='US',
        ),
    )
    assert neg_cost.status_code == 422
    assert neg_cost.json()['detail']['issues'][0]['field'] == 'profit'

    # unit_cost without positive quantity -> 422 on quantity
    no_qty_unit = batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='UNITX', value='100',
            unit_cost='50', asset_type='stock', market='US',
        ),
    )
    assert no_qty_unit.status_code == 422
    assert no_qty_unit.json()['detail']['issues'][0]['field'] == 'quantity'

    # Saving AMZN using explicit unit_cost converts cleanly to total cost ~50.00 and resolves conflict!
    fixed = batch(
        client,
        holding(
            account_id=amzn_aid, currency='USD', symbol='AMZN', value='49.00',
            unit_cost='200.00', quantity='0.25', profit='-1.00', profit_kind='holding',
            asset_type='stock', market='US', expected_id=raw_item['id'],
        ),
    )
    assert fixed.status_code == 200, fixed.text
    pos_fixed = next(p for p in current(client)['positions'] if p['symbol'] == 'AMZN')
    assert pos_fixed['cost_conflict'] is False
    assert abs(Decimal(pos_fixed['cost']) - Decimal('50.00')) < Decimal('0.001')
    assert Decimal(pos_fixed['profit']) == Decimal('-1.00')

    # Clearing (archived=True) a legacy conflicting record must NOT be blocked
    legacy_aid = unassigned_account_id('USD', 'stock:US:USD:OLDX')
    with Session.begin() as s:
        snap = ManualSnapshot(
            owner_id='legacy', account_id=legacy_aid, symbol='OLDX',
            value=Decimal('100'), cost=Decimal('500'), quantity=Decimal('1'),
            profit=Decimal('-10'), profit_kind='holding', asset_type='stock', market='US',
            market_symbol='', note='', source_choice=None, archived=False,
            as_of=datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc),
        )
        s.add(snap)
        s.flush()
        oldx_id = snap.id
    assert batch(
        client,
        holding(
            account_id=legacy_aid, currency='USD', symbol='OLDX', value='100',
            cost='500', quantity='1', profit='-10', profit_kind='holding',
            asset_type='stock', market='US', expected_id=oldx_id, archived=True,
        ),
    ).status_code == 200


def test_qqqm_derived_cost_cumulative_exclusion_weekend_quotes_failure_stale_and_manual_fallback(client, monkeypatch):
    from datetime import datetime, timezone
    from app import manual_holdings as mh
    from app import market as market_mod
    from app.db import Quote, Session

    sunday_now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    friday_close = datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc)
    stale_old_date = datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(mh, 'now', lambda: sunday_now)

    # Save QQQM (missing cost & qty, explicit holding -40.00 -> derived cost 450.00),
    # AMZN (entered qty 0.25, explicit holding -1.00 -> derived cost 50.00),
    # CUMONLY (cumulative profit only -> must NOT be holding P&L or derive cost),
    # UNSPECONLY (unspecified profit only -> must NOT be holding P&L or derive cost)
    assert batch(
        client,
        holding(account_id=None, currency='USD', symbol='QQQM', value='410', profit='-40.00', profit_kind='holding', asset_type='etf', market='US', as_of=friday_close.isoformat()),
        holding(account_id=None, currency='USD', symbol='AMZN', value='49.00', quantity='0.25', profit='-1.00', profit_kind='holding', asset_type='stock', market='US', as_of=friday_close.isoformat()),
        holding(account_id=None, currency='USD', symbol='CUMONLY', value='500', profit='50', profit_kind='cumulative', asset_type='stock', market='US', as_of=friday_close.isoformat()),
        holding(account_id=None, currency='USD', symbol='UNSPECONLY', value='300', profit='20', profit_kind='unspecified', asset_type='stock', market='US', as_of=friday_close.isoformat()),
    ).status_code == 200

    # Dashboard read MUST NEVER perform outbound network calls
    def forbid_network(_probe):
        raise AssertionError('dashboard read must never call fetch_quote')

    monkeypatch.setattr(market_mod, 'fetch_quote', forbid_network)
    dash_before = client.get('/api/dashboard/all').json()
    pos_before = {p['symbol']: p for p in dash_before['holding_view']['positions']}

    qqqm_before = pos_before['QQQM']
    assert Decimal(qqqm_before['cost']) == Decimal('450.00') and qqqm_before['cost_is_estimated'] is True
    assert Decimal(qqqm_before['profit']) == Decimal('-40.00') and qqqm_before['profit_kind'] == 'holding'
    assert abs(Decimal(qqqm_before['return']) - (Decimal('-40.00') / Decimal('450.00'))) < Decimal('0.0001')
    assert qqqm_before['quantity'] is None and qqqm_before['quantity_is_estimated'] is False

    # Cumulative and unspecified profit NEVER derive cost or enter holding P&L
    assert pos_before['CUMONLY']['cost'] is None and pos_before['CUMONLY']['profit_kind'] == 'cumulative'
    assert pos_before['UNSPECONLY']['cost'] is None and pos_before['UNSPECONLY']['profit_kind'] == 'unspecified'
    usd_ins_before = next(c for c in dash_before['portfolio_insights']['currencies'] if c['currency'] == 'USD')
    assert Decimal(usd_ins_before['known_holding_pnl']) == Decimal('-41.00')  # -40.00 + -1.00 ONLY

    # Active quote verification on a weekend: Friday close accepted, failure recorded cleanly, stale quote rejected
    def fake_fetch(probe):
        if probe.provider_symbol == 'QQQM':
            return {
                'price': Decimal('205.00'),
                'as_of': friday_close,
                'source': 'Yahoo Finance 公开参考行情',
                'extra': {'delay_label': '公开参考行情 · 延迟未知 / 不保证实时', 'asset_type': 'etf', 'market': 'US'},
            }
        if probe.provider_symbol == 'AMZN':
            return {
                'price': Decimal('196.00'),
                'as_of': friday_close,
                'source': 'Yahoo Finance 公开参考行情',
                'extra': {'delay_label': '公开参考行情 · 延迟未知 / 不保证实时', 'asset_type': 'stock', 'market': 'US'},
            }
        if probe.provider_symbol == 'UNSPECONLY':
            return {
                'price': Decimal('100'),
                'as_of': stale_old_date,  # Expired quote (older than Friday close!)
                'source': 'Yahoo Finance 公开参考行情',
                'extra': {'delay_label': '公开参考行情', 'asset_type': 'stock', 'market': 'US'},
            }
        raise RuntimeError('simulated yahoo failure')

    monkeypatch.setattr(market_mod, 'fetch_quote', fake_fetch)
    verify_res = client.post('/api/manual-holdings/quotes/verify', json={})
    assert verify_res.status_code == 200, verify_res.text
    vdata = verify_res.json()
    assert vdata['checked'] == 4 and vdata['updated'] == 3 and vdata['failed'] == 1

    # Restore network ban before reading dashboard again
    monkeypatch.setattr(market_mod, 'fetch_quote', forbid_network)
    dash_after = client.get('/api/dashboard/all').json()
    pos_after = {p['symbol']: p for p in dash_after['holding_view']['positions']}

    # QQQM: missing quantity estimated from reliable Friday close (410 / 205.00 = 2), avg_cost = 450.00 / 2 = 225.00
    qqqm = pos_after['QQQM']
    assert Decimal(qqqm['quantity']) == Decimal('2')
    assert qqqm['quantity_is_estimated'] is True and qqqm['quantity_source'] == 'estimated_from_quote'
    assert Decimal(qqqm['avg_cost']) == Decimal('225.00') and qqqm['avg_cost_is_estimated'] is True
    assert qqqm['reference_quote']['stale'] is False
    assert '休市' in qqqm['reference_quote']['freshness']
    # Raw manual history is untouched (cost & quantity still None in ManualSnapshot!)
    qqqm_hist = client.get(f"/api/manual-holdings/{qqqm['account_id']}/QQQM/history").json()
    assert qqqm_hist[0]['cost'] is None and qqqm_hist[0]['quantity'] is None

    # AMZN: entered quantity 0.25 is NOT overwritten; reconciled against 196.00 * 0.25 = 49.00
    amzn = pos_after['AMZN']
    assert Decimal(amzn['quantity']) == Decimal('0.25') and amzn['quantity_is_estimated'] is False
    rec = amzn['quote_reconciliation']
    assert rec is not None and rec['status'] == 'aligned'
    assert abs(Decimal(rec['quote_value']) - Decimal('49.00')) < Decimal('0.001')

    # CUMONLY (fetch failed): NOT miscalculated, error surfaced clearly
    cum = pos_after['CUMONLY']
    assert cum['quantity'] is None and cum['quantity_is_estimated'] is False
    assert cum['reference_quote'] is not None and cum['reference_quote']['error']

    # UNSPECONLY (stale quote): marked stale and MUST NOT estimate quantity
    unspec = pos_after['UNSPECONLY']
    assert unspec['reference_quote']['stale'] is True
    assert unspec['quantity'] is None and unspec['quantity_is_estimated'] is False

    # Manual reference price fallback for CUMONLY (500 / 250 = 2) clears error and estimates quantity cleanly
    ref_res = client.post('/api/manual-holdings/reference-quotes', json={
        'account_id': cum['account_id'],
        'symbol': 'CUMONLY',
        'currency': 'USD',
        'price': '250',
        'as_of': friday_close.isoformat(),
        'source': '券商截图',
        'asset_type': 'stock',
        'market': 'US',
    })
    assert ref_res.status_code == 200, ref_res.text
    cum_after_ref = next(p for p in current(client)['positions'] if p['symbol'] == 'CUMONLY')
    assert Decimal(cum_after_ref['quantity']) == Decimal('2') and cum_after_ref['quantity_is_estimated'] is True
    assert cum_after_ref['reference_quote']['manual_entry'] is True and cum_after_ref['reference_quote']['error'] is None

    # Ensure manual reference quotes NEVER contaminate ledger valuation for unmapped ledger positions
    bid = upload(client, [deposit('1000'), row(id='buy-qqqm', symbol='QQQM', q='1', p='200')])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    ledger_dash = client.get('/api/dashboard/test').json()
    assert ledger_dash['positions'][0]['symbol'] == 'QQQM'
    assert ledger_dash['positions'][0]['quote'] is None and ledger_dash['positions'][0]['value'] is None

    # Multi-source aggregation: add a second manual QQQM on 'test' (value 205.00, qty 1, cost 200, source_choice='manual')
    assert batch(
        client,
        holding(
            account_id='test', currency='USD', symbol='QQQM', value='205.00', cost='200', quantity='1',
            asset_type='etf', market='US', source_choice='manual', as_of=friday_close.isoformat(),
        ),
    ).status_code == 200
    final_dash = client.get('/api/dashboard/all').json()
    qqqm_asset = next(a for a in final_dash['holding_view']['assets'] if a['symbol'] == 'QQQM')
    assert qqqm_asset['row_count'] == 2
    assert Decimal(qqqm_asset['value']) == Decimal('615.00')
    assert Decimal(qqqm_asset['cost']) == Decimal('650.00') and qqqm_asset['cost_is_estimated'] is True
    assert Decimal(qqqm_asset['quantity']) == Decimal('3') and qqqm_asset['quantity_is_estimated'] is True
    assert Decimal(qqqm_asset['profit']) == Decimal('-35.00')
    qqqm_ins = next(
        a for a in next(c for c in final_dash['portfolio_insights']['currencies'] if c['currency'] == 'USD')['assets']
        if a['symbol'] == 'QQQM'
    )
    assert Decimal(qqqm_ins['holding_pnl']) == Decimal('-35.00')
    assert Decimal(qqqm_ins['cost']) == Decimal('650.00') and qqqm_ins['cost_is_estimated'] is True
    assert Decimal(qqqm_ins['quantity']) == Decimal('3') and qqqm_ins['quantity_is_estimated'] is True

    # Entered quantity + large deviation (>5%) triggers mismatch status; entered quantity + stale quote yields stale_quote
    assert batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='DEVTEST', value='150', quantity='1',
            asset_type='stock', market='US', as_of=friday_close.isoformat(),
        ),
        holding(
            account_id=None, currency='USD', symbol='STALETEST', value='100', quantity='1',
            asset_type='stock', market='US', as_of=friday_close.isoformat(),
        ),
    ).status_code == 200
    assert client.post('/api/manual-holdings/reference-quotes', json={
        'symbol': 'DEVTEST', 'currency': 'USD', 'price': '100',
        'as_of': friday_close.isoformat(), 'source': 'QA', 'asset_type': 'stock', 'market': 'US',
    }).status_code == 200
    assert client.post('/api/manual-holdings/reference-quotes', json={
        'symbol': 'STALETEST', 'currency': 'USD', 'price': '100',
        'as_of': stale_old_date.isoformat(), 'source': 'QA', 'asset_type': 'stock', 'market': 'US',
    }).status_code == 200
    extra_assets = {a['symbol']: a for a in current(client)['assets']}
    dev_rec = extra_assets['DEVTEST']['rows'][0]['quote_reconciliation']
    assert dev_rec['status'] == 'mismatch' and Decimal(dev_rec['value_diff']) == Decimal('50')
    assert extra_assets['DEVTEST']['has_quote_reconciliation_issue'] is True
    stale_rec = extra_assets['STALETEST']['rows'][0]['quote_reconciliation']
    assert stale_rec['status'] == 'stale_quote' and stale_rec['quote_value'] is None
    assert extra_assets['STALETEST']['has_quote_reconciliation_issue'] is False

    # Owner isolation for manual reference quotes: another owner must NOT see legacy's QQQM reference quote
    monkeypatch.setenv('LOCAL_OWNER', 'owner-isolated-quote')
    assert batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='QQQM', value='410', profit='-40.00',
            profit_kind='holding', asset_type='etf', market='US', as_of=friday_close.isoformat(),
        ),
    ).status_code == 200
    iso_qqqm = next(p for p in current(client)['positions'] if p['symbol'] == 'QQQM')
    assert iso_qqqm['reference_quote'] is None and iso_qqqm['quantity'] is None


def test_unit_cost_high_precision_overflow_underflow_and_legacy_conflict_clear_delete(client):
    from datetime import datetime, timezone
    from app.db import ManualSnapshot, Session
    from app.manual_holdings import unassigned_account_id

    # 1. Exact QA regression: unit_cost 235.45 * 120 = 28254 (29 digits at 24dp -> must NOT 500!)
    qa_item = holding(
        account_id=None, currency='USD', symbol='QAUNIT', value='28500',
        unit_cost='235.45', quantity='120', asset_type='stock', market='US',
    )
    assert client.post('/api/manual-holdings/preview', json={'items': [qa_item]}).status_code == 200
    r_ok = batch(client, qa_item)
    assert r_ok.status_code == 200, r_ok.text
    qa_pos = next(p for p in current(client)['positions'] if p['symbol'] == 'QAUNIT')
    assert Decimal(qa_pos['cost']) == Decimal('28254')
    assert Decimal(qa_pos['avg_cost']) == Decimal('235.45')
    assert Decimal(qa_pos['profit']) == Decimal('246')

    # 2. Large valid product (well over 28 significant digits with 24dp) succeeds without InvalidOperation
    big_ok = batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='BIGOK', value='1234567890123456',
            unit_cost='1234567890.123456', quantity='1000000', asset_type='stock', market='US',
        ),
    )
    assert big_ok.status_code == 200, big_ok.text

    # 3. Zero unit_cost * positive quantity is legitimately 0 (not non-zero underflow)
    zero_ok = batch(
        client,
        holding(
            account_id=None, currency='USD', symbol='ZEROUNIT', value='100',
            unit_cost='0', quantity='120', asset_type='stock', market='US',
        ),
    )
    assert zero_ok.status_code == 200, zero_ok.text
    assert Decimal(next(p for p in current(client)['positions'] if p['symbol'] == 'ZEROUNIT')['cost']) == Decimal('0')

    # 4. Overflow beyond Numeric(60, 24) storable max (< 1e36) returns 422, NEVER 500
    overflow_item = holding(
        account_id=None, currency='USD', symbol='OVFL', value='100',
        unit_cost='9' * 36, quantity='10', asset_type='stock', market='US',
    )
    r_ovf_prev = client.post('/api/manual-holdings/preview', json={'items': [overflow_item]})
    assert r_ovf_prev.status_code == 422
    assert r_ovf_prev.json()['detail']['issues'][0]['field'] == 'cost'
    assert batch(client, overflow_item).status_code == 422

    # 5. Non-zero product rounding to 0 at 24 decimal places returns 422, NEVER silently 0 or 500
    underflow_item = holding(
        account_id=None, currency='USD', symbol='UDFL', value='1',
        unit_cost='0.0000000000001', quantity='0.0000000000001', asset_type='stock', market='US',
    )
    r_udf_prev = client.post('/api/manual-holdings/preview', json={'items': [underflow_item]})
    assert r_udf_prev.status_code == 422
    assert r_udf_prev.json()['detail']['issues'][0]['field'] == 'cost'
    assert batch(client, underflow_item).status_code == 422

    # 6. Legacy conflicting record with wrong cost can be BOTH cleared (清仓) AND permanently deleted (删除)
    legacy_aid = unassigned_account_id('USD', 'stock:US:USD:BADOLD')
    with Session.begin() as s:
        snap = ManualSnapshot(
            owner_id='legacy', account_id=legacy_aid, symbol='BADOLD',
            value=Decimal('49.00'), cost=Decimal('200.00'), quantity=Decimal('0.25'),
            profit=Decimal('-1.00'), profit_kind='holding', asset_type='stock', market='US',
            market_symbol='', note='legacy bad cost', source_choice=None, archived=False,
            as_of=datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc),
        )
        s.add(snap)
        s.flush()
        bad_id = snap.id

    # Clear legacy conflicting record -> 200
    r_clr = batch(
        client,
        holding(
            account_id=legacy_aid, currency='USD', symbol='BADOLD', value='49.00',
            cost='200.00', quantity='0.25', profit='-1.00', profit_kind='holding',
            asset_type='stock', market='US', expected_id=bad_id, archived=True,
        ),
    )
    assert r_clr.status_code == 200, r_clr.text
    cleared_hist = client.get(f'/api/manual-holdings/{legacy_aid}/BADOLD/history').json()
    assert len(cleared_hist) == 2 and cleared_hist[0]['archived'] is True

    # Permanently delete legacy conflicting record (after clear) -> 200, deletes all versions
    r_del = client.post('/api/manual-holdings/delete', json={
        'account_id': legacy_aid, 'symbol': 'BADOLD', 'expected_id': cleared_hist[0]['id'],
    })
    assert r_del.status_code == 200 and r_del.json() == {'deleted': 2, 'replayed': False}
    assert client.get(f'/api/manual-holdings/{legacy_aid}/BADOLD/history').json() == []

    # Also test deleting an ACTIVE (not yet cleared) legacy conflicting record directly -> 200
    legacy_aid2 = unassigned_account_id('USD', 'stock:US:USD:BADOLD2')
    with Session.begin() as s:
        snap2 = ManualSnapshot(
            owner_id='legacy', account_id=legacy_aid2, symbol='BADOLD2',
            value=Decimal('49.00'), cost=Decimal('200.00'), quantity=Decimal('0.25'),
            profit=Decimal('-1.00'), profit_kind='holding', asset_type='stock', market='US',
            market_symbol='', note='legacy bad cost active', source_choice=None, archived=False,
            as_of=datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc),
        )
        s.add(snap2)
        s.flush()
        bad_id2 = snap2.id
    r_del2 = client.post('/api/manual-holdings/delete', json={
        'account_id': legacy_aid2, 'symbol': 'BADOLD2', 'expected_id': bad_id2,
    })
    assert r_del2.status_code == 200 and r_del2.json() == {'deleted': 1, 'replayed': False}
    assert client.get(f'/api/manual-holdings/{legacy_aid2}/BADOLD2/history').json() == []


def test_news_overview_tracks_manual_override_exclusion_archive_and_source_free(client):
    bid = upload(client, [deposit('1000'), row(id='buy-aaa', symbol='AAA', q='1', p='100')])
    assert client.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert batch(
        client,
        holding(account_id='test', symbol='AAA', value='130', asset_type='stock', market='US', source_choice='manual'),
        holding(account_id=None, currency='CNY', symbol='510300', value='2000', asset_type='etf', market='CN_SH'),
    ).status_code == 200

    ov = client.get('/api/news/overview').json()
    ins = client.get('/api/dashboard/all').json()['portfolio_insights']
    ov_by_cur = {c['currency']: set(c['asset_keys']) for c in ov['currencies']}
    ins_by_cur = {c['currency']: {a['key'] for a in c['assets']} for c in ins['currencies']}
    assert ov_by_cur == ins_by_cur
    assert 'stock:US:USD:AAA' in ov_by_cur['USD']
    assert 'stock:CN_SH:CNY:510300.SS' in ov_by_cur['CNY']

    # Archive manual AAA and exclude ledger AAA -> USD becomes cash-only with zero security entries
    aaa_manual = next(m for m in current(client)['manual_items'] if m['symbol'] == 'AAA')
    assert batch(
        client,
        holding(
            account_id='test', symbol='AAA', value='130', asset_type='stock', market='US',
            expected_id=aaa_manual['id'], source_choice='manual', archived=True,
        ),
    ).status_code == 200
    assert client.post('/api/ledger-holdings/exclude', json={
        'account_id': 'test', 'symbol': 'AAA', 'excluded': True,
    }).status_code == 200

    ov2 = client.get('/api/news/overview').json()
    usd2 = next(c for c in ov2['currencies'] if c['currency'] == 'USD')
    assert usd2['asset_keys'] == []
    assert usd2['coverage']['effective_asset_count'] == 0
    assert 'stock:US:USD:AAA' not in ov2['assets_by_key']







