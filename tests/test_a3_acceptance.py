"""A3 acceptance tests (100% synthetic/offline, zero network, zero daily DB):
1. Shared `market_data.gateway` host allowlist, HTTPS enforcement, URL encoding,
   TTL cache (stale fallback on transient outage), and bounded retry/backoff.
2. `valuation_core` exact cross-currency PnL additivity (`price_pnl + fx_pnl == net_pnl`),
   decimal/time helpers, and cross-page reconciliation checks.
3. Verify `market.py` and `main.py` route OKX/Yahoo/Eastmoney requests through shared gateway.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import valuation_core as vc  # noqa: E402
from app.market_data import gateway as gw  # noqa: E402


def test_gateway_allowlist_https_encoding_cache_and_retry():
    gw.reset_gateway_state()
    with pytest.raises(ValueError, match='HTTPS'):
        gw.validate_public_url('http://www.okx.com/api/v5/market/ticker?instId=SOL-USDT')
    with pytest.raises(ValueError, match='未授权'):
        gw.validate_public_url('https://evil.example.com/steal')

    assert gw.encode_symbol('0700.HK') == '0700.HK'
    assert gw.encode_symbol('BTC-USDT', safe='-') == 'BTC-USDT'
    assert gw.encode_symbol('^GSPC') == '%5EGSPC'

    # Retry on 503 then succeed & cache!
    r503 = MagicMock(status_code=503, content=b'busy')
    r200 = MagicMock(status_code=200, content=b'{"code":"0","data":[{"last":"100"}]}')
    r200.raise_for_status = lambda: None
    fake_client = MagicMock()
    fake_client.get.side_effect = [r503, r200]

    with patch.object(gw, 'get_http_client', return_value=fake_client):
        d1 = gw.fetch_okx_ticker('SOL-USDT', cache_ttl=30.0)
        assert d1['data'][0]['last'] == '100'
        assert fake_client.get.call_count == 2
        # Cache hit -> zero extra upstream call!
        d2 = gw.fetch_okx_ticker('SOL-USDT', cache_ttl=30.0)
        assert d2 == d1
        assert fake_client.get.call_count == 2

    # Stale fallback on outage preserves good cached data
    fake_fail = MagicMock()
    fake_fail.get.side_effect = RuntimeError('upstream down')
    with patch.object(gw, 'get_http_client', return_value=fake_fail):
        text = gw.fetch_text(
            'https://www.okx.com/api/v5/market/ticker?instId=SOL-USDT',
            cache_ttl=0.0,
            max_retries=0,
            allow_stale_on_error=True,
        )
        assert '"last":"100"' in text

    # Oversized response rejected
    big_resp = MagicMock(status_code=200, content=b'x' * (gw.MAX_RESPONSE_BYTES + 1))
    big_resp.raise_for_status = lambda: None
    fake_big = MagicMock()
    fake_big.get.return_value = big_resp
    with patch.object(gw, 'get_http_client', return_value=fake_big):
        with pytest.raises(ValueError, match='过大'):
            gw.fetch_text('https://www.okx.com/api/v5/market/ticker?instId=BIG-USDT', max_retries=0)


def test_valuation_core_additivity_and_cross_page_reconciliation():
    res = vc.compute_cross_currency_pnl_components(
        open_val_orig=Decimal('1000'),
        close_val_orig=Decimal('1250'),
        flow_orig=Decimal('200'),
        rate_open=Decimal('7.10'),
        rate_close=Decimal('7.20'),
        rate_flow=Decimal('7.15'),
    )
    # Exact accounting identity: price_pnl + fx_pnl == net_pnl!
    assert res['price_pnl'] + res['fx_pnl'] == res['net_pnl']
    assert res['price_pnl'] == Decimal('360.00')  # (1250 - 1000 - 200) * 7.20

    # Cross-page reconciliation: pass within tolerance, fail on drift
    ok = vc.reconcile_cross_page_totals(
        overview_total='10000.00',
        holdings_total='10000.02',
        live_total='10000.01',
        calendar_pnl='120.50',
        live_pnl='120.50',
    )
    assert ok['ok'] is True and ok['diffs'] == []

    bad = vc.reconcile_cross_page_totals(
        overview_total='10000.00',
        holdings_total='10005.00',
        calendar_pnl='120.50',
        live_pnl='100.00',
    )
    assert bad['ok'] is False and len(bad['diffs']) == 2


def test_market_and_main_route_through_shared_gateway():
    for rel in ('market.py', 'main.py', 'pnl_calendar.py', 'live_quote_engine.py', 'instrument_resolver.py', 'market_data/providers.py'):
        src = (API_DIR / 'app' / rel).read_text(encoding='utf-8')
        assert 'gateway' in src and ('fetch_text' in src or 'fetch_json' in src or 'fetch_okx_ticker' in src or 'fetch_eastmoney_pingzhong' in src or 'get_http_client' in src), f'{rel} not routed through shared gateway'


def test_real_business_entry_cross_page_reconciliation_with_flow_and_fx():
    """Verify full-portfolio live projection, sub-portfolio projection, and valuation_core
    agree down to the exact cent with intraday external buy flow and cross-currency FX move!
    """
    from datetime import date, datetime
    from app import portfolio_live as pl
    from app import portfolio_subportfolio as subp

    d = date(2026, 12, 20)
    t0 = int(datetime(2026, 12, 20, 0, 0, tzinfo=subp.BJ_TZ).timestamp())
    t_buy = int(datetime(2026, 12, 20, 10, 0, tzinfo=subp.BJ_TZ).timestamp())
    t_end = int(datetime(2026, 12, 20, 15, 0, tzinfo=subp.BJ_TZ).timestamp())

    fx_open = {'rates': {'USD': '1', 'CNY': '7.10'}, 'fx_as_of_date': '2026-12-19'}
    fx_close = {'rates': {'USD': '1', 'CNY': '7.20'}, 'fx_as_of_date': '2026-12-20'}

    # Holding: open=1000 USD, buy external flow=+200 USD at 10:00 (FX=7.20), close=1250 USD -> price PnL=+50 USD
    stored_doc = {
        'schema': pl.LIVE_SCHEMA_VERSION,
        'date': d.isoformat(),
        'latest_seq': 3,
        'curve_version': 1,
        'fx_open': fx_open,
        'fx_close': fx_close,
        'per_currency': {
            'USD': {
                'opening_total': '1000',
                'closing_total': '1250',
                'closing_total_no_fund_est': '1250',
                'net_flow': '200',
                'cn_fund_pnl': '0',
                'equity_pnl': '50',
                'crypto_pnl': '0',
                'flows': [{'ts': t_buy, 'at': '2026-12-20T10:00:00+08:00', 'amount': '200', 'fx_rates': fx_close['rates']}],
            }
        },
        'fund_details': [],
        'unvalued_items': [],
        'pending_verification': [],
        'stale_warnings': [],
        'points': [
            {
                'seq': 1, 'ts': t0, 't': '00:00',
                'by_currency': {'USD': {'opening_total': '1000', 'total_assets': '1000', 'total_assets_no_fund_est': '1000', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}},
                'fx': {'rates': fx_open['rates'], 'as_of_date': '2026-12-19'},
            },
            {
                'seq': 2, 'ts': t_buy, 't': '10:00',
                'by_currency': {'USD': {'opening_total': '1000', 'total_assets': '1200', 'total_assets_no_fund_est': '1200', 'net_flow': '200', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}},
                'fx': {'rates': fx_close['rates'], 'as_of_date': '2026-12-20'},
            },
            {
                'seq': 3, 'ts': t_end, 't': '15:00',
                'by_currency': {'USD': {'opening_total': '1000', 'total_assets': '1250', 'total_assets_no_fund_est': '1250', 'net_flow': '200', 'cn_fund_pnl': '0', 'equity_pnl': '50', 'crypto_pnl': '0'}},
                'fx': {'rates': fx_close['rates'], 'as_of_date': '2026-12-20'},
            },
        ],
    }
    assets_doc = {
        'schema': subp.SUB_ASSETS_SCHEMA_VERSION,
        'date': d.isoformat(),
        'latest_seq': 3,
        'curve_version': 1,
        'fx_open': fx_open,
        'fx_close': fx_close,
        'assets': {
            'stock:SYMA': {
                'asset_key': 'stock:SYMA', 'symbol': 'SYMA', 'currency': 'USD', 'market': 'US',
                'asset_type': 'stock', 'category': 'equity', 'active_market': 'US',
                'valuation_tier': 'market_quote', 'valuation_label': '实时报价',
                'is_unvalued': False, 'has_intraday_series': True,
                'open_val': '1000', 'close_val': '1250', 'close_val_no_fund_est': '1250',
                'pnl': '50', 'pnl_no_fund_est': '50',
                'capital_flows': [{'ts': t_buy, 't': '10:00', 'amount': '200'}],
                'points': [
                    {'ts': t0, 't': '00:00', 'val': '1000', 'pnl': '0', 'intraday_quote': True},
                    {'ts': t_buy, 't': '10:00', 'val': '1200', 'pnl': '0', 'is_trade': True},
                    {'ts': t_end, 't': '15:00', 'val': '1250', 'pnl': '50', 'intraday_quote': True},
                ],
            }
        },
    }
    cur_h = [{'key': 'stock:SYMA', 'symbol': 'SYMA', 'currency': 'USD', 'market': 'US', 'value': '1250'}]

    full_view = pl._convert_stored_live_doc(stored_doc, 'CNY', mode='live')
    sub_view = subp.build_subportfolio_payload(stored_doc, assets_doc, cur_h, ['stock:SYMA'], 'CNY', target_day=d)
    core = vc.compute_cross_currency_pnl_components(
        open_val_orig=Decimal('1000'),
        close_val_orig=Decimal('1250'),
        flow_orig=Decimal('200'),
        rate_open=Decimal('7.10'),
        rate_close=Decimal('7.20'),
        rate_flow=Decimal('7.20'),
    )
    chk = vc.reconcile_cross_page_totals(
        overview_total=core['close_disp'],
        holdings_total=sub_view['total_market_value'],
        live_total=full_view['total_assets'],
        calendar_pnl=core['net_pnl'],
        live_pnl=full_view['net_pnl'],
    )
    assert chk['ok'] is True, f'Cross-page drift detected: {chk}'
    assert sub_view['net_pnl'] == full_view['net_pnl']
    assert Decimal(sub_view['price_pnl']) == Decimal('360')  # (1250 - 1000 - 200) * 7.20
    assert Decimal(sub_view['fx_pnl']) == Decimal('100')     # 1000 * (7.20 - 7.10)

    # Legacy flow WITH timestamp `ts` and NO `fx_rates` MUST use future-free curve FX (7.20 at t_buy),
    # matching both header, every point, and sub-portfolio! (No lookahead into future points either!)
    legacy_no_fx_doc = {
        **stored_doc,
        'per_currency': {
            'USD': {
                **stored_doc['per_currency']['USD'],
                'flows': [{'ts': t_buy, 'at': '2026-12-20T10:00:00+08:00', 'amount': '200'}],
            }
        },
    }
    legacy_comp = pl.compact_live_doc(legacy_no_fx_doc)
    full_legacy = pl._convert_stored_live_doc(legacy_comp, 'CNY', mode='live')
    sub_legacy = subp.build_subportfolio_payload(legacy_comp, assets_doc, cur_h, ['stock:SYMA'], 'CNY', target_day=d)
    assert Decimal(full_legacy['net_pnl']) == Decimal('460')
    assert Decimal(sub_legacy['net_pnl']) == Decimal('460')
    assert Decimal(full_legacy['points'][-1]['net_pnl']) == Decimal('460')
    assert Decimal(sub_legacy['points'][-1]['net_pnl']) == Decimal('460')

    # Anti-lookahead: if flow happened BEFORE the 7.20 FX point, it MUST use 7.10 (never future 7.20!)
    early_flow_doc = {
        **stored_doc,
        'per_currency': {
            'USD': {
                **stored_doc['per_currency']['USD'],
                'flows': [{'ts': t_buy - 60, 'amount': '200'}],
            }
        },
    }
    full_early = pl._convert_stored_live_doc(early_flow_doc, 'CNY', mode='live')
    # 1250*7.20 - 1000*7.10 - 200*7.10 = 9000 - 7100 - 1420 = 480
    assert Decimal(full_early['net_pnl']) == Decimal('480')
