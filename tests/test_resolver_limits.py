"""Zero-network unit tests for P0b instrument resolver verification and batch limits."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import threading
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app import instrument_resolver as resolver
from app.db import request_owner
from app.instrument_resolver import (
    ResolveRequest,
    ResolveRowInput,
    resolve_instruments,
    resolve_instruments_with_profiles,
)


def _make_profile(
    *,
    profile_id: str = 'prof-1',
    owner_id: str = 'owner-a',
    display_name: str = 'My Local Holdings Corp',
    asset_type: str = 'stock',
    market: str = 'US',
    exchange: str = 'NASDAQ',
    currency: str = 'USD',
    raw_symbol: str = 'MYLOCAL',
    canonical_code: str = 'MYLOCAL',
    provider_symbol: str = 'MYLOCAL',
) -> SimpleNamespace:
    return SimpleNamespace(
        id=profile_id,
        owner_id=owner_id,
        display_name=display_name,
        asset_type=asset_type,
        market=market,
        exchange=exchange,
        currency=currency,
        raw_symbol=raw_symbol,
        canonical_code=canonical_code,
        provider_symbol=provider_symbol,
        external_ids={'custom': canonical_code},
        verified_at=datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc),
    )


def _yahoo_payload(quotes: list[dict]) -> str:
    return json.dumps({'quotes': quotes})


def test_yahoo_fuzzy_mismatch_filtered_and_never_auto_prefills(monkeypatch):
    responses = {
        'q=AMZ&': _yahoo_payload([
            {
                'symbol': 'AMZN',
                'quoteType': 'EQUITY',
                'longname': 'Amazon.com, Inc.',
                'exchange': 'NMS',
                'currency': 'USD',
            }
        ]),
        'q=AAPL&': _yahoo_payload([
            {
                'symbol': 'AAPL.MX',
                'quoteType': 'EQUITY',
                'longname': 'Apple Inc.',
                'exchange': 'MEX',
                'currency': 'MXN',
            },
            {
                'symbol': 'AAPLY',
                'quoteType': 'EQUITY',
                'longname': 'Apple Fuzzy ADR',
                'exchange': 'NMS',
                'currency': 'USD',
            },
        ]),
        'q=BF-B&': _yahoo_payload([
            {
                'symbol': 'BF-A',
                'quoteType': 'EQUITY',
                'longname': 'Brown-Forman Corp Class A',
                'exchange': 'NYQ',
                'currency': 'USD',
            },
            {
                'symbol': 'BF-B',
                'quoteType': 'EQUITY',
                'longname': 'Brown-Forman Corporation Class B',
                'exchange': 'NYQ',
                'currency': 'USD',
            },
        ]),
        'q=SHEL.L&': _yahoo_payload([
            {
                'symbol': 'SHEL',
                'quoteType': 'EQUITY',
                'longname': 'Shell plc ADR',
                'exchange': 'NYQ',
                'currency': 'USD',
            }
        ]),
        'q=7203.T&': _yahoo_payload([
            {
                'symbol': 'TM',
                'quoteType': 'EQUITY',
                'longname': 'Toyota Motor Corp ADR',
                'exchange': 'NYQ',
                'currency': 'USD',
            },
            {
                'symbol': '7203',
                'quoteType': 'EQUITY',
                'longname': 'Toyota Missing Suffix',
                'exchange': 'JPX',
                'currency': 'JPY',
            },
        ]),
    }

    def fake_get(url: str, *, referer=None, timeout=None) -> str:
        for marker, body in responses.items():
            if marker in url:
                return body
        return _yahoo_payload([])

    monkeypatch.setattr(resolver, '_safe_public_get', fake_get)

    body = ResolveRequest(
        allow_network=True,
        rows=[
            ResolveRowInput(client_row_id='fuzzy-us', symbol='AMZ', market='US', currency='USD'),
            ResolveRowInput(client_row_id='foreign-suffix', symbol='AAPL', market='US', currency='USD'),
            ResolveRowInput(client_row_id='class-share', symbol='BF.B', market='US', currency='USD'),
            ResolveRowInput(client_row_id='gb-missing-suffix', symbol='SHEL', market='GB', currency='GBP'),
            ResolveRowInput(client_row_id='jp-missing-suffix', symbol='7203', market='JP', currency='JPY'),
        ],
    )
    resp = resolve_instruments_with_profiles([], body, owner='owner-a')
    by_id = {row['client_row_id']: row for row in resp['results']}

    # Single fuzzy Yahoo hit (AMZN for AMZ) MUST NOT auto-prefill.
    assert by_id['fuzzy-us']['status'] == 'no_match'
    assert by_id['fuzzy-us']['auto_prefill'] is False
    assert by_id['fuzzy-us']['candidates'] == []

    # AAPL.MX and AAPLY must be filtered out; only local AAPL catalog entry remains.
    assert by_id['foreign-suffix']['status'] == 'matched'
    assert [c['source'] for c in by_id['foreign-suffix']['candidates']] == ['local_catalog']

    # BF.B normalizes to BF-B; BF-A filtered out, exact Yahoo BF-B matched.
    assert by_id['class-share']['status'] == 'matched'
    assert by_id['class-share']['auto_prefill'] is True
    assert by_id['class-share']['candidates'][0]['source'] == 'yahoo_finance'
    assert by_id['class-share']['candidates'][0]['canonical_code'] == 'BF-B'

    # Non-US markets must retain their market suffixes (.L / .T).
    assert by_id['gb-missing-suffix']['status'] == 'no_match'
    assert by_id['gb-missing-suffix']['auto_prefill'] is False
    assert by_id['jp-missing-suffix']['status'] == 'no_match'
    assert by_id['jp-missing-suffix']['auto_prefill'] is False


def test_yahoo_preserves_hk_leading_zeros_and_market_suffixes(monkeypatch):
    def fake_get(url: str, *, referer=None, timeout=None) -> str:
        if 'q=0005.HK&' in url:
            return _yahoo_payload([
                {
                    'symbol': '5.HK',
                    'quoteType': 'EQUITY',
                    'longname': 'HSBC Missing Leading Zeros',
                    'exchange': 'HKG',
                    'currency': 'HKD',
                },
                {
                    'symbol': '0050.HK',
                    'quoteType': 'EQUITY',
                    'longname': 'Wrong HK Ticker 0050',
                    'exchange': 'HKG',
                    'currency': 'HKD',
                },
                {
                    'symbol': '0005',
                    'quoteType': 'EQUITY',
                    'longname': 'HSBC Missing Suffix',
                    'exchange': 'HKG',
                    'currency': 'HKD',
                },
                {
                    'symbol': '0005.HK',
                    'quoteType': 'EQUITY',
                    'longname': 'HSBC Holdings plc',
                    'exchange': 'HKG',
                    'currency': 'HKD',
                },
            ])
        if 'q=0001.HK&' in url:
            # Only invalid leading-zero-stripped result returned -> must not match.
            return _yahoo_payload([
                {
                    'symbol': '1.HK',
                    'quoteType': 'EQUITY',
                    'longname': 'CK Hutchison Missing Zeros',
                    'exchange': 'HKG',
                    'currency': 'HKD',
                }
            ])
        if 'q=000001.SZ&' in url:
            return _yahoo_payload([
                {
                    'symbol': '000001.SS',
                    'quoteType': 'EQUITY',
                    'longname': 'Wrong Shanghai Suffix',
                    'exchange': 'SHH',
                    'currency': 'CNY',
                }
            ])
        if 'q=600036.SS&' in url:
            return _yahoo_payload([
                {
                    'symbol': '600036.SZ',
                    'quoteType': 'EQUITY',
                    'longname': 'Wrong Shenzhen Suffix',
                    'exchange': 'SHZ',
                    'currency': 'CNY',
                },
                {
                    'symbol': '600036.SS',
                    'quoteType': 'EQUITY',
                    'longname': 'China Merchants Bank Co., Ltd.',
                    'exchange': 'SHH',
                    'currency': 'CNY',
                },
            ])
        return _yahoo_payload([])

    monkeypatch.setattr(resolver, '_safe_public_get', fake_get)

    # Direct fetch verification for CN_SZ wrong suffix (isolated from local catalog).
    sz_cands = resolver.fetch_yahoo_candidates('000001', 'CN_SZ', 'stock', 'CNY', '2026-10-20T00:00:00+00:00')
    assert sz_cands == []

    body = ResolveRequest(
        allow_network=True,
        rows=[
            ResolveRowInput(client_row_id='hk-valid', symbol='00005', market='HK', currency='HKD'),
            ResolveRowInput(client_row_id='hk-dropped-zeros', symbol='00001', market='HK', currency='HKD'),
            ResolveRowInput(client_row_id='cn-sh-valid', symbol='600036', market='CN_SH', currency='CNY'),
        ],
    )
    resp = resolve_instruments_with_profiles([], body, owner='owner-a')
    by_id = {row['client_row_id']: row for row in resp['results']}

    assert by_id['hk-valid']['status'] == 'matched'
    assert by_id['hk-valid']['auto_prefill'] is True
    assert len(by_id['hk-valid']['candidates']) == 1
    hk_cand = by_id['hk-valid']['candidates'][0]
    assert hk_cand['raw_symbol'] == '00005'
    assert hk_cand['canonical_code'] == '0005.HK'
    assert hk_cand['external_ids']['hkex_code'] == '00005'

    assert by_id['hk-dropped-zeros']['status'] == 'no_match'
    assert by_id['hk-dropped-zeros']['auto_prefill'] is False
    assert by_id['hk-dropped-zeros']['candidates'] == []

    assert by_id['cn-sh-valid']['status'] == 'matched'
    assert by_id['cn-sh-valid']['auto_prefill'] is True
    assert by_id['cn-sh-valid']['candidates'][0]['source'] == 'yahoo_finance'
    assert by_id['cn-sh-valid']['candidates'][0]['canonical_code'] == '600036.SS'


def test_fund_and_okx_returned_code_and_pair_consistency(monkeypatch):
    def fake_get(url: str, *, referer=None, timeout=None) -> str:
        if 'pingzhongdata/110022.js' in url:
            return 'var fS_code = "110023"; var fS_name = "错误基金";'
        if 'pingzhongdata/110024.js' in url:
            return 'var fS_code = "110024"; var fS_code = "110025"; var fS_name = "冲突代码基金";'
        if 'pingzhongdata/000099.js' in url:
            return 'var fS_code = "99"; var fS_name = "丢前导零基金";'
        if 'pingzhongdata/110025.js' in url:
            return 'var fS_code = "110025"; var fS_name = "易方达消费行业股票";'
        if 'instId=ADA-USDT' in url:
            return json.dumps({
                'code': '0',
                'data': [{'instId': 'ADA-USDC', 'instType': 'SPOT', 'baseCcy': 'ADA', 'quoteCcy': 'USDC'}],
            })
        if 'instId=DOT-USDT' in url:
            return json.dumps({
                'code': '0',
                'data': [{'instId': 'DOT-USDT', 'instType': 'SWAP', 'baseCcy': 'DOT', 'quoteCcy': 'USDT'}],
            })
        if 'instId=LINK-USDT' in url:
            return json.dumps({
                'code': '0',
                'data': [{'instId': 'LINK-USDT', 'instType': 'SPOT', 'baseCcy': 'WLINK', 'quoteCcy': 'USDT'}],
            })
        if 'instId=AVAX-USDT' in url:
            return json.dumps({
                'code': '0',
                'data': [{'instId': 'AVAX-USDT', 'instType': 'SPOT', 'baseCcy': 'AVAX', 'quoteCcy': 'USDT'}],
            })
        if 'instId=UNI-USDT' in url:
            return json.dumps({
                'code': '0',
                'data': [{'instId': 'UNI-USDT', 'instType': 'SPOT', 'baseCcy': 'UNI', 'quoteCcy': 'USDT'}],
            })
        return json.dumps({'code': '0', 'data': []})

    monkeypatch.setattr(resolver, '_safe_public_get', fake_get)

    body = ResolveRequest(
        allow_network=True,
        rows=[
            ResolveRowInput(client_row_id='fund-mismatch', symbol='110022', market='FUND_CN', asset_type='fund'),
            ResolveRowInput(client_row_id='fund-conflict', symbol='110024', market='FUND_CN', asset_type='fund'),
            ResolveRowInput(client_row_id='fund-no-zeros', symbol='000099', market='FUND_CN', asset_type='fund'),
            ResolveRowInput(client_row_id='fund-ok', symbol='110025', market='FUND_CN', asset_type='fund'),
            ResolveRowInput(client_row_id='okx-pair-mismatch', symbol='ADA', market='CRYPTO', currency='USDT'),
            ResolveRowInput(client_row_id='okx-non-spot', symbol='DOT', market='CRYPTO', currency='USDT'),
            ResolveRowInput(client_row_id='okx-base-mismatch', symbol='LINK', market='CRYPTO', currency='USDT'),
            ResolveRowInput(client_row_id='okx-ok', symbol='AVAX', market='CRYPTO', currency='USDT'),
        ],
    )
    resp = resolve_instruments_with_profiles([], body, owner='owner-a')
    by_id = {row['client_row_id']: row for row in resp['results']}

    for bad_id in (
        'fund-mismatch',
        'fund-conflict',
        'fund-no-zeros',
        'okx-pair-mismatch',
        'okx-non-spot',
        'okx-base-mismatch',
    ):
        assert by_id[bad_id]['status'] == 'no_match', bad_id
        assert by_id[bad_id]['auto_prefill'] is False, bad_id
        assert by_id[bad_id]['candidates'] == [], bad_id

    assert by_id['fund-ok']['status'] == 'matched'
    assert by_id['fund-ok']['auto_prefill'] is True
    assert by_id['fund-ok']['candidates'][0]['canonical_code'] == '110025'

    assert by_id['okx-ok']['status'] == 'matched'
    assert by_id['okx-ok']['auto_prefill'] is True
    assert by_id['okx-ok']['candidates'][0]['provider_symbol'] == 'AVAX-USDT'

    # Cross-coin market_symbol mismatch (symbol=AVAX, market_symbol=UNI-USDT) must mark conflict and forbid auto_prefill.
    mismatch_resp = resolve_instruments_with_profiles(
        [],
        ResolveRequest(
            allow_network=True,
            rows=[
                ResolveRowInput(
                    client_row_id='crypto-msym-mismatch',
                    symbol='AVAX',
                    market='CRYPTO',
                    currency='USDT',
                    market_symbol='UNI-USDT',
                )
            ],
        ),
        owner='owner-a',
    )
    row = mismatch_resp['results'][0]
    assert row['auto_prefill'] is False
    assert row['status'] == 'ambiguous'
    assert any('代码不一致' in msg for msg in row['candidates'][0]['conflicts'])


def test_default_local_mode_makes_zero_outbound_calls_for_100_rows(monkeypatch):
    def forbid_network(*args, **kwargs):
        raise AssertionError('Default local mode must never make outbound network calls')

    monkeypatch.setattr(resolver, '_safe_public_get', forbid_network)
    monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', forbid_network)
    monkeypatch.setattr(resolver, 'fetch_eastmoney_fund_candidates', forbid_network)
    monkeypatch.setattr(resolver, 'fetch_okx_spot_candidates', forbid_network)

    rows = [
        ResolveRowInput(client_row_id='r001', symbol='AAPL', market='US', currency='USD'),
        ResolveRowInput(client_row_id='r002', symbol='MYLOCAL', market='US', currency='USD'),
        ResolveRowInput(client_row_id='r003', symbol='BTC-USDT-SWAP', market='CRYPTO', currency='USDT'),
    ] + [
        ResolveRowInput(client_row_id=f'r{idx:03d}', symbol=f'LOC{idx:03d}', market='US', currency='USD')
        for idx in range(4, 101)
    ]

    req = ResolveRequest(rows=rows)
    assert req.allow_network is False

    resp = resolve_instruments_with_profiles([_make_profile()], req, owner='owner-a')
    assert resp['allow_network'] is False
    assert len(resp['results']) == 100
    assert [r['client_row_id'] for r in resp['results']] == [row.client_row_id for row in rows]
    assert all(r['used_network'] is False for r in resp['results'])
    assert resp['results'][0]['status'] == 'matched'
    assert resp['results'][1]['status'] == 'matched'
    assert resp['results'][1]['candidates'][0]['source'] == 'local_profile'
    assert resp['results'][2]['is_derivative'] is True


def test_batch_100_rows_caps_outbound_queries_at_8_preserves_local_candidates_order_and_dedup(monkeypatch):
    lock = threading.Lock()
    active = 0
    max_active = 0
    called_symbols: list[str] = []

    def fake_yahoo(raw_symbol: str, market: str, asset_type: str, currency, verified_at: str):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            called_symbols.append(raw_symbol)
        try:
            time.sleep(0.02)
            return [{
                'candidate_id': f'yahoo:stock:{market}:{raw_symbol}',
                'display_name': f'{raw_symbol} Corp',
                'asset_type': 'stock',
                'market': market,
                'exchange': 'NASDAQ',
                'currency': 'USD',
                'raw_symbol': raw_symbol,
                'canonical_code': raw_symbol,
                'provider_symbol': raw_symbol,
                'external_ids': {'yahoo': raw_symbol},
                'source': 'yahoo_finance',
                'source_label': resolver.SOURCE_LABELS['yahoo_finance'],
                'verified_at': verified_at,
                'conflicts': [],
                'scope_notice': None,
                'existing_profile_id': None,
            }]
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', fake_yahoo)

    rows: list[ResolveRowInput] = [
        ResolveRowInput(client_row_id=f'r{i:03d}', symbol=f'SYM{i:02d}', market='US', currency='USD')
        for i in range(1, 11)
    ]
    rows.append(ResolveRowInput(client_row_id='r011', symbol='AAPL', market='US', currency='USD'))
    rows.append(ResolveRowInput(client_row_id='r012', symbol='MYLOCAL', market='US', currency='USD'))
    # Duplicates of an online-resolved row and a batch-limit-skipped local row
    rows.append(ResolveRowInput(client_row_id='r013', symbol='SYM01', market='US', currency='USD'))
    rows.append(ResolveRowInput(client_row_id='r014', symbol='AAPL', market='US', currency='USD'))
    rows.extend(
        ResolveRowInput(client_row_id=f'r{i:03d}', symbol=f'EXTRA{i:03d}', market='US', currency='USD')
        for i in range(15, 101)
    )
    assert len(rows) == 100

    resp = resolve_instruments_with_profiles(
        [_make_profile()],
        ResolveRequest(rows=rows, allow_network=True),
        owner='owner-a',
    )

    assert len(called_symbols) == resolver.MAX_BATCH_NETWORK_QUERIES == 8
    assert set(called_symbols) == {f'SYM{i:02d}' for i in range(1, 9)}
    assert 1 <= max_active <= resolver.MAX_NETWORK_CONCURRENCY
    assert resp['deduplicated_count'] == 2
    assert [r['client_row_id'] for r in resp['results']] == [row.client_row_id for row in rows]

    by_id = {r['client_row_id']: r for r in resp['results']}

    for i in range(1, 9):
        rid = f'r{i:03d}'
        assert by_id[rid]['used_network'] is True
        assert by_id[rid]['status'] == 'matched'
        assert by_id[rid]['auto_prefill'] is True

    # Rows 9 & 10 exceed the 8-query outbound cap -> skipped with reason.
    for rid in ('r009', 'r010'):
        assert by_id[rid]['used_network'] is False
        assert by_id[rid]['status'] == 'no_match'
        assert by_id[rid]['scope_notice'] is not None
        assert '8' in by_id[rid]['scope_notice']

    # Row 11 (AAPL) and Row 12 (MYLOCAL) exceed cap but MUST still return local candidates + reason.
    assert by_id['r011']['used_network'] is False
    assert by_id['r011']['status'] == 'matched'
    assert by_id['r011']['candidates'][0]['source'] == 'local_catalog'
    assert by_id['r011']['scope_notice'] is not None and '8' in by_id['r011']['scope_notice']

    assert by_id['r012']['used_network'] is False
    assert by_id['r012']['status'] == 'matched'
    assert by_id['r012']['candidates'][0]['source'] == 'local_profile'
    assert by_id['r012']['scope_notice'] is not None and '8' in by_id['r012']['scope_notice']

    # Deduplication preserves reference and independent candidate clones.
    assert by_id['r013']['deduplicated_from'] == 'r001'
    assert by_id['r013']['status'] == 'matched'
    assert by_id['r014']['deduplicated_from'] == 'r011'
    assert by_id['r014']['candidates'][0]['source'] == 'local_catalog'


def test_batch_uses_concurrency_for_outbound_queries(monkeypatch):
    barrier = threading.Barrier(2, timeout=1.0)

    def fake_yahoo(raw_symbol: str, market: str, asset_type: str, currency, verified_at: str):
        barrier.wait()
        return [{
            'candidate_id': f'yahoo:stock:{market}:{raw_symbol}',
            'display_name': f'{raw_symbol} Inc',
            'asset_type': 'stock',
            'market': market,
            'exchange': 'NASDAQ',
            'currency': 'USD',
            'raw_symbol': raw_symbol,
            'canonical_code': raw_symbol,
            'provider_symbol': raw_symbol,
            'external_ids': {'yahoo': raw_symbol},
            'source': 'yahoo_finance',
            'source_label': resolver.SOURCE_LABELS['yahoo_finance'],
            'verified_at': verified_at,
            'conflicts': [],
            'scope_notice': None,
            'existing_profile_id': None,
        }]

    monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', fake_yahoo)

    resp = resolve_instruments_with_profiles(
        [],
        ResolveRequest(
            allow_network=True,
            rows=[
                ResolveRowInput(client_row_id='c1', symbol='CONC1', market='US', currency='USD'),
                ResolveRowInput(client_row_id='c2', symbol='CONC2', market='US', currency='USD'),
            ],
        ),
        owner='owner-a',
    )
    assert [r['status'] for r in resp['results']] == ['matched', 'matched']


def test_batch_time_budget_does_not_stall_on_slow_requests_and_keeps_fast_and_local_results(monkeypatch):
    monkeypatch.setattr(resolver, 'BATCH_NETWORK_BUDGET_SECONDS', 0.25)
    monkeypatch.setattr(resolver, 'PER_REQUEST_TIMEOUT_SECONDS', 0.20)
    release_slow = threading.Event()

    def fake_yahoo(raw_symbol: str, market: str, asset_type: str, currency, verified_at: str):
        if raw_symbol in {'AAPL', 'SLOWX'}:
            release_slow.wait(timeout=5.0)
            return []
        return [{
            'candidate_id': f'yahoo:stock:{market}:{raw_symbol}',
            'display_name': f'{raw_symbol} Fast Corp',
            'asset_type': 'stock',
            'market': market,
            'exchange': 'NASDAQ',
            'currency': 'USD',
            'raw_symbol': raw_symbol,
            'canonical_code': raw_symbol,
            'provider_symbol': raw_symbol,
            'external_ids': {'yahoo': raw_symbol},
            'source': 'yahoo_finance',
            'source_label': resolver.SOURCE_LABELS['yahoo_finance'],
            'verified_at': verified_at,
            'conflicts': [],
            'scope_notice': None,
            'existing_profile_id': None,
        }]

    monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', fake_yahoo)

    rows = [
        ResolveRowInput(client_row_id='slow-local', symbol='AAPL', market='US', currency='USD'),
        ResolveRowInput(client_row_id='slow-unknown', symbol='SLOWX', market='US', currency='USD'),
        ResolveRowInput(client_row_id='fast-1', symbol='FAST1', market='US', currency='USD'),
        ResolveRowInput(client_row_id='fast-2', symbol='FAST2', market='US', currency='USD'),
        ResolveRowInput(client_row_id='fast-3', symbol='FAST3', market='US', currency='USD'),
        ResolveRowInput(client_row_id='fast-4', symbol='FAST4', market='US', currency='USD'),
    ]

    started = time.monotonic()
    try:
        resp = resolve_instruments_with_profiles(
            [],
            ResolveRequest(rows=rows, allow_network=True),
            owner='owner-a',
        )
        elapsed = time.monotonic() - started
    finally:
        release_slow.set()

    # Batch MUST return near budget (~0.25s) and MUST NOT wait 5s for slow threads.
    assert elapsed < 1.5
    assert [r['client_row_id'] for r in resp['results']] == [row.client_row_id for row in rows]
    by_id = {r['client_row_id']: r for r in resp['results']}

    for fid in ('fast-1', 'fast-2', 'fast-3', 'fast-4'):
        assert by_id[fid]['status'] == 'matched'
        assert by_id[fid]['auto_prefill'] is True

    # Slow row with local candidate preserves local candidate + reports timeout error.
    assert len(by_id['slow-local']['candidates']) == 1
    assert by_id['slow-local']['candidates'][0]['source'] == 'local_catalog'
    assert by_id['slow-local']['error'] is not None

    # Slow row without local candidate reports error and never auto-prefills.
    assert by_id['slow-unknown']['status'] == 'error'
    assert by_id['slow-unknown']['auto_prefill'] is False
    assert by_id['slow-unknown']['error'] is not None


def test_single_row_network_failure_isolated_and_no_secret_leak(monkeypatch):
    def fake_yahoo(raw_symbol: str, market: str, asset_type: str, currency, verified_at: str):
        if raw_symbol in {'FAIL1', 'MSFT'}:
            raise RuntimeError('https://internal.example/api?token=TOPSECRET_LEAK')
        return [{
            'candidate_id': f'yahoo:stock:{market}:{raw_symbol}',
            'display_name': f'{raw_symbol} Good Corp',
            'asset_type': 'stock',
            'market': market,
            'exchange': 'NASDAQ',
            'currency': 'USD',
            'raw_symbol': raw_symbol,
            'canonical_code': raw_symbol,
            'provider_symbol': raw_symbol,
            'external_ids': {'yahoo': raw_symbol},
            'source': 'yahoo_finance',
            'source_label': resolver.SOURCE_LABELS['yahoo_finance'],
            'verified_at': verified_at,
            'conflicts': [],
            'scope_notice': None,
            'existing_profile_id': None,
        }]

    monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', fake_yahoo)

    rows = [
        ResolveRowInput(client_row_id='ok-1', symbol='GOOD1', market='US', currency='USD'),
        ResolveRowInput(client_row_id='err-1', symbol='FAIL1', market='US', currency='USD'),
        ResolveRowInput(client_row_id='ok-2', symbol='GOOD2', market='US', currency='USD'),
        ResolveRowInput(client_row_id='err-local', symbol='MSFT', market='US', currency='USD'),
    ]
    resp = resolve_instruments_with_profiles([], ResolveRequest(rows=rows, allow_network=True), owner='owner-a')
    by_id = {r['client_row_id']: r for r in resp['results']}

    assert by_id['ok-1']['status'] == 'matched' and by_id['ok-1']['error'] is None
    assert by_id['ok-2']['status'] == 'matched' and by_id['ok-2']['error'] is None

    assert by_id['err-1']['status'] == 'error'
    assert by_id['err-1']['auto_prefill'] is False
    assert by_id['err-1']['error'] is not None
    assert 'TOPSECRET_LEAK' not in by_id['err-1']['error']
    assert 'https://' not in by_id['err-1']['error']

    assert len(by_id['err-local']['candidates']) == 1
    assert by_id['err-local']['candidates'][0]['source'] == 'local_catalog'
    assert by_id['err-local']['error'] is not None
    assert 'TOPSECRET_LEAK' not in by_id['err-local']['error']


def test_explicit_owner_enforced_isolated_and_no_cross_thread_db_access(monkeypatch):
    # 1. Fail closed when owner is missing or reserved.
    token = request_owner.set(None)
    try:
        req = ResolveRequest(rows=[ResolveRowInput(client_row_id='x1', symbol='AAPL', market='US')])
        with pytest.raises(HTTPException) as exc_missing:
            resolve_instruments_with_profiles([], req)
        assert exc_missing.value.status_code == 403

        for bad_owner in ('', '__no_owner__', '__anonymous__'):
            with pytest.raises(HTTPException) as exc_bad:
                resolve_instruments_with_profiles([], req, owner=bad_owner)
            assert exc_bad.value.status_code == 403

        # 2. Cross-owner isolation + zero cross-thread DB/ORM access even when request_owner ContextVar is None.
        main_tid = threading.get_ident()
        worker_tids: list[int] = []
        db_call_tids: list[int] = []

        class MainThreadOnlyProfile:
            def __init__(self, data: dict):
                object.__setattr__(self, '_data', data)

            def __getattribute__(self, name: str):
                if threading.get_ident() != main_tid:
                    raise AssertionError('ORM profile attribute accessed from worker thread')
                if name in ('_data', '__class__'):
                    return object.__getattribute__(self, name)
                data = object.__getattribute__(self, '_data')
                if name in data:
                    return data[name]
                raise AttributeError(name)

        own_profile = MainThreadOnlyProfile(vars(_make_profile(profile_id='p-a', owner_id='owner-a', raw_symbol='OWNONLY', canonical_code='OWNONLY')))
        other_profile = MainThreadOnlyProfile(vars(_make_profile(profile_id='p-b', owner_id='owner-b', raw_symbol='OTHERONLY', canonical_code='OTHERONLY', display_name='Other Owner Secret')))

        class FakeSession:
            def scalars(self, stmt):
                tid = threading.get_ident()
                assert tid == main_tid, 'DB query must never run on worker thread'
                db_call_tids.append(tid)
                return [own_profile, other_profile]

        def fake_yahoo(raw_symbol: str, market: str, asset_type: str, currency, verified_at: str):
            worker_tids.append(threading.get_ident())
            return []

        monkeypatch.setattr(resolver, 'fetch_yahoo_candidates', fake_yahoo)

        resp = resolve_instruments(
            FakeSession(),
            ResolveRequest(
                allow_network=True,
                rows=[
                    ResolveRowInput(client_row_id='own', symbol='OWNONLY', market='US', currency='USD'),
                    ResolveRowInput(client_row_id='other', symbol='OTHERONLY', market='US', currency='USD'),
                ],
            ),
            owner='owner-a',
        )

        assert db_call_tids == [main_tid]
        assert len(worker_tids) == 2
        by_id = {r['client_row_id']: r for r in resp['results']}
        assert by_id['own']['status'] == 'matched'
        assert by_id['own']['candidates'][0]['existing_profile_id'] == 'p-a'
        assert by_id['other']['status'] == 'no_match'
        assert by_id['other']['candidates'] == []
    finally:
        request_owner.reset(token)


def test_safe_public_get_clamps_timeout_to_remaining_batch_budget(monkeypatch):
    captured_timeouts: list[float] = []

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self, n: int) -> bytes:
            return _yahoo_payload([
                {
                    'symbol': 'CLAMP',
                    'quoteType': 'EQUITY',
                    'longname': 'Clamp Test Inc',
                    'exchange': 'NMS',
                    'currency': 'USD',
                }
            ]).encode('utf-8')

    class FakeOpener:
        def open(self, req, timeout=None):
            captured_timeouts.append(timeout)
            return FakeResp()

    monkeypatch.setattr(resolver, 'build_opener', lambda *handlers: FakeOpener())
    monkeypatch.setattr(resolver, 'BATCH_NETWORK_BUDGET_SECONDS', 0.6)
    monkeypatch.setattr(resolver, 'PER_REQUEST_TIMEOUT_SECONDS', 4.0)

    resp = resolve_instruments_with_profiles(
        [],
        ResolveRequest(
            allow_network=True,
            rows=[ResolveRowInput(client_row_id='t1', symbol='CLAMP', market='US', currency='USD')],
        ),
        owner='owner-a',
    )
    assert resp['results'][0]['status'] == 'matched'
    assert len(captured_timeouts) == 1
    assert 0.05 <= captured_timeouts[0] <= 0.65
