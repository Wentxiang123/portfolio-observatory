from decimal import Decimal
from test_api import client, isolated_uploads, upload
from test_domain import deposit

def test_currency_cash(client):
    bid=upload(client,[deposit()])
    assert client.post(f'/api/batches/{bid}/commit',json={'version':1}).status_code==200
    def put(currency,amount,expected=None):
        return client.put('/api/portfolio/cash',json=dict(currency=currency,amount=amount,expected=expected)).status_code
    def dash():
        return client.get('/api/dashboard/all').json()
    original=dash()
    assert put('USD','120.15')==200
    assert put('CNY','99')==200
    assert put('USDT','3.001')==200
    assert put('USD','500')==409
    assert put('EUR','-1')==422
    d=dash()
    assert d['ledger_version']==original['ledger_version']
    assert not d['holding_view']['assets']
    totals={g['currency']:Decimal(g['total_with_cash']) for g in d['portfolio_insights']['currencies']}
    assert totals=={'USD':Decimal('120.15'),'CNY':99,'USDT':Decimal('3.001')}
    assert put('USD','0','120.15')==200
    assert put('USD',None,'0')==200
    assert put('CNY',None,'99')==200
    assert {g['currency']:Decimal(g['cash']) for g in dash()['holding_view']['groups']}=={'USD':1000,'USDT':Decimal('3.001')}
