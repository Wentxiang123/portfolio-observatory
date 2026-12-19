from datetime import timedelta
from decimal import Decimal
import pytest

from test_api import client, isolated_uploads
from app import fx
from app.db import Session, Setting, now


def test_convert_amount_cross_currency():
    rates = {'USD': '1', 'CNY': '7.25', 'HKD': '7.80', 'USDT': '1.0002'}
    assert fx.convert_amount(Decimal('100'), 'USD', 'USD', rates) == Decimal('100')
    assert fx.convert_amount(Decimal('100'), 'USD', 'CNY', rates) == Decimal('725')
    cny_to_hkd = fx.convert_amount(Decimal('725'), 'CNY', 'HKD', rates)
    assert cny_to_hkd is not None
    assert abs(cny_to_hkd - Decimal('780')) < Decimal('0.0001')
    assert fx.convert_amount(Decimal('10'), 'UNKNOWN', 'CNY', rates) is None


def test_fx_caching_refresh_and_stale_fallback(client, monkeypatch):
    calls = {'count': 0}

    def fake_live():
        calls['count'] += 1
        cny = '7.2100' if calls['count'] == 1 else '7.2650'
        return {
            'base': 'USD',
            'rates': {'USD': '1', 'CNY': cny, 'HKD': '7.78', 'USDT': '1.0001'},
            'source': 'MockFX',
            'as_of': now().isoformat(),
            'fetched_at': now().isoformat(),
            'stale': False,
            'error': None,
        }

    monkeypatch.setattr(fx, 'fetch_live_fx_snapshot', fake_live)
    monkeypatch.setattr(fx, 'throttle', lambda *a, **kw: None)

    # Clear existing cache
    with Session.begin() as s:
        row = s.get(Setting, fx.FX_CACHE_KEY)
        if row:
            s.delete(row)

    # First call fetches live
    r1 = client.get('/api/fx/rates')
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1['rates']['CNY'] == '7.2100'
    assert d1['stale'] is False
    assert calls['count'] == 1

    # Second call within TTL uses cache without calling provider again
    r2 = client.get('/api/fx/rates')
    assert r2.status_code == 200
    assert r2.json()['rates']['CNY'] == '7.2100'
    assert calls['count'] == 1

    # Dashboard includes fx_rates
    dash = client.get('/api/dashboard/all').json()
    assert dash['fx_rates']['rates']['CNY'] == '7.2100'

    # Explicit refresh fetches updated rate (rates are not stuck static)
    r3 = client.post('/api/fx/refresh')
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3['rates']['CNY'] == '7.2650'
    assert d3['stale'] is False
    assert calls['count'] == 2

    # When cache expires and provider fails, fall back to cached rate with stale=True
    with Session.begin() as s:
        row = s.get(Setting, fx.FX_CACHE_KEY)
        expired_time = (now() - fx.FX_CACHE_TTL - timedelta(minutes=5)).isoformat()
        row.value = {**row.value, 'fetched_at': expired_time}

    def fail_live():
        raise RuntimeError('network down')

    monkeypatch.setattr(fx, 'fetch_live_fx_snapshot', fail_live)
    r4 = client.get('/api/fx/rates')
    assert r4.status_code == 200
    d4 = r4.json()
    assert d4['rates']['CNY'] == '7.2650'
    assert d4['stale'] is True
    assert d4['error']
