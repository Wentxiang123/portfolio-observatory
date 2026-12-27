"""Synthetic P0b acceptance tests (B1-B2): resolver, owned research profiles, rebind, preferences, FKs, and migration 0004."""
import importlib.util
from pathlib import Path
import urllib.request
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.exc import IntegrityError

from app import instrument_resolver
from app.db import (
    Account,
    Base,
    ProfileBinding,
    ProfilePreference,
    ResearchProfile,
    Session,
    engine,
    now,
    request_owner,
)
from test_api import client, isolated_uploads
from test_news_desk import _assert_no_valuation_keys, batch, holding


def _load_migration_0004():
    root = Path(__file__).resolve().parents[1]
    path = root / 'migrations' / 'versions' / '0004_research_profiles.py'
    spec = importlib.util.spec_from_file_location('mig_0004_research_profiles', path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_b1_fixed_samples_resolution_offline_local_first_and_public_allowlist(client, monkeypatch):
    c = client

    def forbid_network(*args, **kwargs):
        raise AssertionError('Offline local-first resolution must not make outbound network calls')

    monkeypatch.setattr(urllib.request, 'urlopen', forbid_network)
    monkeypatch.setattr(instrument_resolver, '_safe_public_get', forbid_network)

    # Strict public-parameter allowlist: private fields or arbitrary URLs must be rejected with 422
    for bad_row in (
        {'client_row_id': 'bad-val', 'symbol': 'AMZN', 'value': '1000'},
        {'client_row_id': 'bad-qty', 'symbol': 'AMZN', 'quantity': '5'},
        {'client_row_id': 'bad-acc', 'symbol': 'AMZN', 'account_id': 'test'},
        {'client_row_id': 'bad-note', 'symbol': 'AMZN', 'note': 'private'},
        {'client_row_id': 'bad-url', 'symbol': 'https://evil.example/AMZN'},
    ):
        resp = c.post('/api/instruments/resolve', json={'rows': [bad_row], 'allow_network': False})
        assert resp.status_code == 422, bad_row

    # B1 fixed sample set in one batch (including duplicate row to verify deduplication)
    payload = {
        'allow_network': False,
        'rows': [
            {'client_row_id': 'r-amzn', 'symbol': 'AMZN', 'currency': 'USD', 'market': 'US'},
            {'client_row_id': 'r-amzn-dup', 'symbol': 'AMZN', 'currency': 'USD', 'market': 'US'},
            {'client_row_id': 'r-qqqm', 'symbol': 'QQQM', 'currency': 'USD', 'market': 'US'},
            {'client_row_id': 'r-qqqm-wrong-type', 'symbol': 'QQQM', 'currency': 'USD', 'market': 'US', 'asset_type': 'stock'},
            {'client_row_id': 'r-000001-ambig', 'symbol': '000001', 'currency': 'CNY'},
            {'client_row_id': 'r-000001-fund', 'symbol': '000001', 'currency': 'CNY', 'market': 'FUND_CN', 'asset_type': 'fund'},
            {'client_row_id': 'r-0700', 'symbol': '0700', 'currency': 'HKD', 'market': 'HK'},
            {'client_row_id': 'r-sol-spot', 'symbol': 'SOL', 'currency': 'USDT', 'market': 'CRYPTO', 'asset_type': 'crypto'},
            {'client_row_id': 'r-sol-ambig', 'symbol': 'SOL'},
            {'client_row_id': 'r-same-name', 'symbol': 'NEIRO', 'currency': 'USDT', 'market': 'CRYPTO'},
            {'client_row_id': 'r-perp', 'symbol': 'SOL-USDT-SWAP', 'currency': 'USDT', 'market': 'CRYPTO'},
            {'client_row_id': 'r-unknown', 'symbol': 'UNKNOWN999', 'currency': 'USD'},
        ],
    }
    resp = c.post('/api/instruments/resolve', json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['allow_network'] is False
    assert body['deduplicated_count'] == 1
    by_id = {item['client_row_id']: item for item in body['results']}

    # AMZN: US stock unique prefill + deduplication
    assert by_id['r-amzn']['status'] == 'matched'
    assert by_id['r-amzn']['auto_prefill'] is True
    assert by_id['r-amzn']['candidates'][0]['asset_type'] == 'stock'
    assert by_id['r-amzn-dup']['deduplicated_from'] == 'r-amzn'

    # QQQM: US ETF explicitly identified as 'etf', NOT inferred from stock:US:USD key prefix
    assert by_id['r-qqqm']['status'] == 'matched'
    assert by_id['r-qqqm']['candidates'][0]['asset_type'] == 'etf'
    # Type mismatch when user chose 'stock' for QQQM -> surfaces conflict and disables auto_prefill
    assert by_id['r-qqqm-wrong-type']['status'] == 'ambiguous'
    assert by_id['r-qqqm-wrong-type']['auto_prefill'] is False
    assert by_id['r-qqqm-wrong-type']['candidates'][0]['conflicts']

    # 000001: preserves leading zeros, ambiguous without market/type, scope reminder when narrowed to FUND_CN
    assert by_id['r-000001-ambig']['raw_symbol'] == '000001'
    assert by_id['r-000001-ambig']['status'] == 'ambiguous'
    assert by_id['r-000001-ambig']['auto_prefill'] is False
    assert {cand['asset_type'] for cand in by_id['r-000001-ambig']['candidates']} == {'stock', 'fund'}

    assert by_id['r-000001-fund']['raw_symbol'] == '000001'
    assert by_id['r-000001-fund']['status'] == 'matched'
    assert by_id['r-000001-fund']['candidates'][0]['asset_type'] == 'fund'
    assert by_id['r-000001-fund']['scope_notice'] and '000001' in by_id['r-000001-fund']['scope_notice']

    # 0700: leading zeros preserved, HKEX 5-digit code separated from Yahoo provider code
    assert by_id['r-0700']['raw_symbol'] == '0700'
    assert by_id['r-0700']['status'] == 'matched'
    assert by_id['r-0700']['candidates'][0]['canonical_code'] == '0700.HK'
    assert by_id['r-0700']['candidates'][0]['external_ids']['hkex_code'] == '00700'

    # SOL: narrowed crypto spot gets scope reminder; unspecified market is ambiguous
    assert by_id['r-sol-spot']['status'] == 'matched'
    assert by_id['r-sol-spot']['scope_notice'] and 'SOL' in by_id['r-sol-spot']['scope_notice']
    assert by_id['r-sol-ambig']['status'] == 'ambiguous'
    assert by_id['r-sol-ambig']['auto_prefill'] is False

    # Same-name token NEIRO -> ambiguous, never auto-prefilled
    assert by_id['r-same-name']['status'] == 'ambiguous'
    assert by_id['r-same-name']['auto_prefill'] is False
    assert by_id['r-same-name']['candidates'][0]['conflicts']

    # Perpetual SOL-USDT-SWAP -> derivative guard, never inherits SOL spot
    assert by_id['r-perp']['status'] == 'no_match'
    assert by_id['r-perp']['is_derivative'] is True
    assert by_id['r-perp']['candidates'] == []
    assert by_id['r-perp']['can_manual_save'] is True

    # Unknown ticker -> no_match, manual save allowed
    assert by_id['r-unknown']['status'] == 'no_match'
    assert by_id['r-unknown']['candidates'] == []
    assert by_id['r-unknown']['can_manual_save'] is True


def test_b1_b2_opt_in_online_resolution_partial_timeout_safe_js_and_no_fanout(client, monkeypatch):
    c = client
    requested_urls: list[str] = []

    def fake_public_get(url: str, *, referer: str | None = None, timeout: float = 6.0) -> str:
        requested_urls.append(url)
        if 'TIMEOUTX' in url:
            raise TimeoutError('synthetic provider timeout')
        if 'query1.finance.yahoo.com' in url and 'BABA' in url:
            return (
                '{"quotes":[{"symbol":"BABA","longname":"Alibaba Group Holding Limited",'
                '"quoteType":"EQUITY","exchDisp":"NYSE","currency":"USD"}]}'
            )
        if 'fund.eastmoney.com/pingzhongdata/000003.js' in url:
            # Includes executable JS outside allowlisted string vars; parser MUST only extract fS_code/fS_name
            return '/* synthetic */ var fS_name = "中海可转债债券A"; var fS_code = "000003"; (function(){throw "never";})();'
        if 'www.okx.com' in url and 'SUI-USDT' in url:
            return '{"code":"0","data":[{"instId":"SUI-USDT","instType":"SPOT"}]}'
        return '{}'

    # Direct allowlist guard on _safe_public_get rejects non-allowlisted arbitrary URLs before network
    with pytest.raises(ValueError):
        instrument_resolver._safe_public_get('https://evil.example/payload')
    with pytest.raises(ValueError):
        instrument_resolver._safe_public_get('http://query1.finance.yahoo.com/v1/finance/search?q=AAPL')

    monkeypatch.setattr(instrument_resolver, '_safe_public_get', fake_public_get)

    resp = c.post('/api/instruments/resolve', json={
        'allow_network': True,
        'rows': [
            {'client_row_id': 'ok-us', 'symbol': 'BABA', 'currency': 'USD', 'market': 'US'},
            {'client_row_id': 'ok-fund', 'symbol': '000003', 'currency': 'CNY', 'market': 'FUND_CN', 'asset_type': 'fund'},
            {'client_row_id': 'ok-crypto', 'symbol': 'SUI', 'currency': 'USDT', 'market': 'CRYPTO', 'asset_type': 'crypto'},
            {'client_row_id': 'fail-timeout', 'symbol': 'TIMEOUTX', 'currency': 'USD', 'market': 'US'},
            {'client_row_id': 'skip-unknown-mkt', 'symbol': 'MYUNKN1', 'currency': 'USD'},
        ],
    })
    assert resp.status_code == 200, resp.text
    by_id = {r['client_row_id']: r for r in resp.json()['results']}

    # Partial timeout does NOT lose successful rows in the same batch
    assert by_id['ok-us']['status'] == 'matched'
    assert by_id['ok-us']['candidates'][0]['display_name'] == 'Alibaba Group Holding Limited'
    assert by_id['ok-fund']['status'] == 'matched'
    assert by_id['ok-fund']['candidates'][0]['display_name'] == '中海可转债债券A'
    assert by_id['ok-fund']['raw_symbol'] == '000003'
    assert by_id['ok-crypto']['status'] == 'matched'
    assert by_id['ok-crypto']['candidates'][0]['provider_symbol'] == 'SUI-USDT'

    assert by_id['fail-timeout']['status'] == 'error'
    assert by_id['fail-timeout']['error']
    assert by_id['fail-timeout']['can_manual_save'] is True

    # Unknown market must NOT fan out to external providers
    assert by_id['skip-unknown-mkt']['used_network'] is False
    assert by_id['skip-unknown-mkt']['scope_notice']
    assert not any('MYUNKN1' in u for u in requested_urls)
    assert len(requested_urls) == 4


def test_b2_save_holding_then_bind_manual_lock_version_conflict_and_consistent_names(client):
    c = client

    # 1. Attempting to bind BEFORE saving holding is rejected (must save holding first to get real asset_key)
    premature = c.post('/api/instruments/profiles', json={
        'rows': [{
            'client_row_id': 'r1',
            'asset_key': 'stock:US:USD:AMZN',
            'display_name': 'Amazon.com, Inc.',
            'asset_type': 'stock',
            'market': 'US',
            'currency': 'USD',
            'raw_symbol': 'AMZN',
        }],
    })
    assert premature.status_code == 422

    # 2. Save holdings first (including US stock AMZN, US ETF QQQM sharing stock: prefix, 000001 fund, unknown offline ticker)
    assert batch(
        c,
        holding(currency='USD', symbol='AMZN', value='1000', asset_type='stock', market='US'),
        holding(currency='USD', symbol='QQQM', value='800', asset_type='etf', market='US'),
        holding(currency='CNY', symbol='000001', value='2500', asset_type='fund', market='FUND_CN'),
        holding(currency='USD', symbol='UNKNOWN999', value='300', asset_type='other', market=''),
    ).status_code == 200

    dash_before = c.get('/api/dashboard/all').json()
    unknown_key = next(a['key'] for a in dash_before['holding_view']['assets'] if a['symbol'] == 'UNKNOWN999')

    # 3. Bind profiles in one batch (includes 1 invalid missing key to verify successful rows are NEVER lost)
    bind_resp = c.post('/api/instruments/profiles', json={
        'rows': [
            {
                'client_row_id': 'b-amzn',
                'asset_key': 'stock:US:USD:AMZN',
                'display_name': 'Amazon.com, Inc.',
                'asset_type': 'stock',
                'market': 'US',
                'currency': 'USD',
                'raw_symbol': 'AMZN',
                'source': 'local_catalog',
            },
            {
                'client_row_id': 'b-qqqm',
                'asset_key': 'stock:US:USD:QQQM',
                'display_name': 'Invesco NASDAQ 100 ETF',
                'asset_type': 'etf',
                'market': 'US',
                'currency': 'USD',
                'raw_symbol': 'QQQM',
                'source': 'local_catalog',
            },
            {
                'client_row_id': 'b-fund',
                'asset_key': 'fund:FUND_CN:CNY:000001',
                'display_name': '华夏成长混合',
                'asset_type': 'fund',
                'market': 'FUND_CN',
                'currency': 'CNY',
                'raw_symbol': '000001',
                'source': 'local_catalog',
            },
            {
                'client_row_id': 'b-unknown',
                'asset_key': unknown_key,
                'display_name': '自填未识别资产',
                'asset_type': 'other',
                'currency': 'USD',
                'raw_symbol': 'UNKNOWN999',
                'source': 'manual',
                'manual_name': True,
            },
            {
                'client_row_id': 'b-missing',
                'asset_key': 'stock:US:USD:DOESNOTEXIST',
                'display_name': 'Missing Holding',
                'asset_type': 'stock',
                'market': 'US',
                'currency': 'USD',
            },
        ],
    })
    assert bind_resp.status_code == 200, bind_resp.text
    bind_body = bind_resp.json()
    assert bind_body['saved'] == 4 and bind_body['failed'] == 1
    res_map = {r['client_row_id']: r for r in bind_body['results']}
    assert res_map['b-missing']['ok'] is False and res_map['b-missing']['status_code'] == 422
    assert res_map['b-qqqm']['profile']['asset_type'] == 'etf'
    assert res_map['b-fund']['profile']['raw_symbol'] == '000001'
    amzn_profile = res_map['b-amzn']['profile']

    # 4. Manual name edit locks display_name; subsequent external update records suggestion without overwriting manual value
    manual_patch = c.patch(f"/api/instruments/profiles/{amzn_profile['id']}", json={
        'version': amzn_profile['version'],
        'display_name': '亚马逊（我的自定义名称）',
        'source': 'manual',
    })
    assert manual_patch.status_code == 200, manual_patch.text
    v2 = manual_patch.json()['profile']
    assert v2['version'] == 2
    assert v2['display_name'] == '亚马逊（我的自定义名称）'
    assert v2['manual_locks'].get('display_name') is True

    # Two-window concurrent update with stale version v1 -> 409
    stale_patch = c.patch(f"/api/instruments/profiles/{amzn_profile['id']}", json={
        'version': 1,
        'display_name': '旧窗口覆盖',
        'source': 'manual',
    })
    assert stale_patch.status_code == 409

    # External update on v2 must NOT overwrite locked manual name, only suggest diff
    ext_patch = c.patch(f"/api/instruments/profiles/{amzn_profile['id']}", json={
        'version': 2,
        'display_name': 'Amazon.com Inc. External',
        'source': 'yahoo_finance',
    })
    assert ext_patch.status_code == 200, ext_patch.text
    assert ext_patch.json()['suggestions_recorded'] is True
    v3 = ext_patch.json()['profile']
    assert v3['display_name'] == '亚马逊（我的自定义名称）'
    assert v3['pending_suggestions']['display_name']['suggested_name'] == 'Amazon.com Inc. External'

    # 5. Four-page shared profile batch lookup & /api/news/overview consistency; zero valuation change
    prof_batch = c.get('/api/instruments/profiles', params={'keys': 'stock:US:USD:AMZN,stock:US:USD:QQQM'}).json()
    assert set(prof_batch['profiles_by_key'].keys()) == {'stock:US:USD:AMZN', 'stock:US:USD:QQQM'}
    assert prof_batch['profiles_by_key']['stock:US:USD:AMZN']['display_name'] == '亚马逊（我的自定义名称）'
    assert prof_batch['profiles_by_key']['stock:US:USD:QQQM']['display_name'] == 'Invesco NASDAQ 100 ETF'

    ov = c.get('/api/news/overview').json()
    _assert_no_valuation_keys(ov)
    assert ov['assets_by_key']['stock:US:USD:AMZN']['display_name'] == '亚马逊（我的自定义名称）'
    assert ov['assets_by_key']['stock:US:USD:QQQM']['display_name'] == 'Invesco NASDAQ 100 ETF'
    assert ov['assets_by_key']['fund:FUND_CN:CNY:000001']['display_name'] == '华夏成长混合'
    assert ov['assets_by_key'][unknown_key]['display_name'] == '自填未识别资产'

    # Aggregate portfolio valuation/insights remain completely unchanged by profile edits
    dash_after = c.get('/api/dashboard/all').json()
    assert dash_after['holding_view']['groups'] == dash_before['holding_view']['groups']
    assert dash_after['portfolio_insights']['currencies'] == dash_before['portfolio_insights']['currencies']


def test_b2_reclassify_unmatched_rebind_preview_confirm_and_https_bookmarks(client):
    c = client

    # 1. Save unclassified holding + another holding (for conflict check), bind profiles
    assert batch(
        c,
        holding(currency='USD', symbol='MYCORP', value='500', asset_type='other', market=''),
        holding(currency='USD', symbol='AMZN', value='1000', asset_type='stock', market='US'),
    ).status_code == 200
    hv = c.get('/api/dashboard/all').json()['holding_view']
    mycorp_manual = next(m for m in hv['manual_items'] if m['symbol'] == 'MYCORP')
    old_key = next(a['key'] for a in hv['assets'] if a['symbol'] == 'MYCORP')
    assert old_key.startswith('unconfirmed:')

    bind = c.post('/api/instruments/profiles', json={
        'rows': [
            {
                'client_row_id': 'p1',
                'asset_key': old_key,
                'display_name': 'MyCorp Research',
                'asset_type': 'other',
                'currency': 'USD',
                'raw_symbol': 'MYCORP',
                'source': 'manual',
                'manual_name': True,
            },
            {
                'client_row_id': 'p2',
                'asset_key': 'stock:US:USD:AMZN',
                'display_name': 'Amazon.com, Inc.',
                'asset_type': 'stock',
                'market': 'US',
                'currency': 'USD',
                'raw_symbol': 'AMZN',
            },
        ],
    }).json()
    p1 = next(r['profile'] for r in bind['results'] if r['client_row_id'] == 'p1')
    p2 = next(r['profile'] for r in bind['results'] if r['client_row_id'] == 'p2')

    # 2. Preferences: reject invalid bookmark URLs; accept bounded tags & clean public HTTPS bookmarks
    for bad_url in (
        'http://example.com/ir',
        'https://127.0.0.1/secret',
        'https://localhost/ir',
        'https://user:pass@example.com/ir',
        'https://example.com/ir?token=1',
        'https://example.com/ir#section',
    ):
        bad = c.put(f"/api/news/profiles/{p1['id']}/preferences", json={
            'version': p1['version'],
            'tags': ['核心'],
            'bookmarks': [{'title': 'Bad', 'url': bad_url, 'note': ''}],
        })
        assert bad.status_code == 422, bad_url

    pref_resp = c.put(f"/api/news/profiles/{p1['id']}/preferences", json={
        'version': p1['version'],
        'tags': ['核心持仓', '财报观察', '核心持仓'],  # duplicates deduplicated
        'bookmarks': [
            {'title': 'MyCorp IR', 'url': 'https://ir.mycorp.example/filings', 'note': '官网公告'},
            {'title': 'SEC Portal', 'url': 'https://www.sec.gov/edgar/search/', 'note': '与系统入口重合验证'},
        ],
    })
    assert pref_resp.status_code == 200, pref_resp.text
    p1 = pref_resp.json()['profile']
    assert p1['version'] == 2
    assert p1['tags'] == ['核心持仓', '财报观察']
    assert len(p1['bookmarks']) == 2

    # Stale version on preferences returns 409 and never touches other asset p2
    assert c.put(f"/api/news/profiles/{p1['id']}/preferences", json={
        'version': 1,
        'tags': ['旧窗口'],
        'bookmarks': [],
    }).status_code == 409
    assert c.get(f"/api/instruments/profiles/{p2['id']}").json()['tags'] == []

    # 3. Reclassify MYCORP from other -> US stock -> old unconfirmed key disappears, new stock:US:USD:MYCORP appears
    assert batch(
        c,
        holding(
            account_id=mycorp_manual['account_id'],
            currency='USD',
            symbol='MYCORP',
            value='500',
            asset_type='stock',
            market='US',
            expected_id=mycorp_manual['id'],
        ),
    ).status_code == 200

    ov_unmatched = c.get('/api/news/overview').json()
    _assert_no_valuation_keys(ov_unmatched)
    assert any(u['id'] == p1['id'] and u['binding_status'] == 'unmatched' for u in ov_unmatched['unmatched_profiles'])
    assert 'stock:US:USD:MYCORP' in ov_unmatched['assets_by_key']

    # 4. Rebind preview -> conflict check on AMZN (already bound to p2)
    conflict_preview = c.post(f"/api/instruments/profiles/{p1['id']}/rebind", json={
        'target_asset_key': 'stock:US:USD:AMZN',
        'version': p1['version'],
        'confirm': False,
    })
    assert conflict_preview.status_code == 200
    assert conflict_preview.json()['can_confirm'] is False
    assert conflict_preview.json()['conflict']['kind'] == 'target_already_bound'
    assert c.post(f"/api/instruments/profiles/{p1['id']}/rebind", json={
        'target_asset_key': 'stock:US:USD:AMZN',
        'version': p1['version'],
        'confirm': True,
        'preview_token': conflict_preview.json()['preview_token'],
    }).status_code == 409

    # 5. Rebind preview -> confirm to stock:US:USD:MYCORP
    preview = c.post(f"/api/instruments/profiles/{p1['id']}/rebind", json={
        'target_asset_key': 'stock:US:USD:MYCORP',
        'version': p1['version'],
        'confirm': False,
        'reason': '待分类转正式美股',
    })
    assert preview.status_code == 200, preview.text
    pv = preview.json()
    assert pv['mode'] == 'preview' and pv['can_confirm'] is True
    assert pv['impact']['affected_tags'] == ['核心持仓', '财报观察']
    assert pv['impact']['affected_bookmarks_count'] == 2

    # Confirm without valid preview_token -> 409
    assert c.post(f"/api/instruments/profiles/{p1['id']}/rebind", json={
        'target_asset_key': 'stock:US:USD:MYCORP',
        'version': p1['version'],
        'confirm': True,
        'preview_token': 'wrong-token',
    }).status_code == 409

    # Confirm with valid preview_token -> transactional rebind with audit trail
    confirmed = c.post(f"/api/instruments/profiles/{p1['id']}/rebind", json={
        'target_asset_key': 'stock:US:USD:MYCORP',
        'version': p1['version'],
        'confirm': True,
        'preview_token': pv['preview_token'],
        'reason': '待分类转正式美股',
    })
    assert confirmed.status_code == 200, confirmed.text
    cf = confirmed.json()
    assert cf['mode'] == 'confirmed'
    assert cf['from_asset_key'] == old_key
    assert cf['to_asset_key'] == 'stock:US:USD:MYCORP'
    rebound = cf['profile']
    assert rebound['binding_status'] == 'matched'
    assert rebound['display_name'] == 'MyCorp Research'  # manual name preserved
    assert rebound['raw_symbol'] == 'MYCORP'
    assert len(rebound['binding_history']) == 2
    old_hist = next(b for b in rebound['binding_history'] if b['asset_key'] == old_key)
    new_hist = next(b for b in rebound['binding_history'] if b['asset_key'] == 'stock:US:USD:MYCORP')
    assert old_hist['is_active'] is False and old_hist['effective_to'] is not None
    assert new_hist['is_active'] is True and new_hist['effective_to'] is None
    assert new_hist['previous_asset_key'] == old_key

    # 6. NewsDesk overview merges user bookmarks alongside SEC system entry & deduplicates overlapping URL preserving provenance
    ov_after = c.get('/api/news/overview').json()
    _assert_no_valuation_keys(ov_after)
    assert ov_after['unmatched_profiles'] == []
    mycorp_info = ov_after['assets_by_key']['stock:US:USD:MYCORP']
    assert mycorp_info['tags'] == ['核心持仓', '财报观察']
    urls = [e['url'] for e in mycorp_info['research_entries']]
    assert urls.count('https://www.sec.gov/edgar/search/') == 1
    sec_entry = next(e for e in mycorp_info['research_entries'] if e['url'] == 'https://www.sec.gov/edgar/search/')
    assert any('个人书签' in src for src in sec_entry['provenance'])
    bm_entry = next(e for e in mycorp_info['research_entries'] if e['url'] == 'https://ir.mycorp.example/filings')
    assert bm_entry['entry_tier'] == 'bookmark' and bm_entry['access_mode'] == 'manual_verify' and bm_entry['auto_fetched'] is False


def test_p0b_owner_isolation_composite_fk_and_active_binding_constraints(client, monkeypatch):
    c = client
    assert batch(c, holding(currency='USD', symbol='AMZN', value='1000', asset_type='stock', market='US')).status_code == 200
    created = c.post('/api/instruments/profiles', json={
        'rows': [{
            'client_row_id': 'r1',
            'asset_key': 'stock:US:USD:AMZN',
            'display_name': 'Amazon Legacy',
            'asset_type': 'stock',
            'market': 'US',
            'currency': 'USD',
            'raw_symbol': 'AMZN',
        }],
    }).json()
    legacy_pid = created['results'][0]['profile']['id']

    # Switch to owner_b -> cross-owner API access MUST return 404
    owner_b = str(uuid4())
    with Session.begin() as s:
        s.add(Account(id='acc-b', owner_id=owner_b, name='Owner B', platform='moomoo', currency='USD'))
    monkeypatch.setenv('LOCAL_OWNER', owner_b)

    assert c.get(f'/api/instruments/profiles/{legacy_pid}').status_code == 404
    assert c.patch(f'/api/instruments/profiles/{legacy_pid}', json={'version': 1, 'display_name': 'Hack'}).status_code == 404
    assert c.put(f'/api/news/profiles/{legacy_pid}/preferences', json={'version': 1, 'tags': ['x'], 'bookmarks': []}).status_code == 404
    assert c.post(f'/api/instruments/profiles/{legacy_pid}/rebind', json={
        'target_asset_key': 'stock:US:USD:AMZN', 'version': 1, 'confirm': False,
    }).status_code == 404
    assert c.get('/api/instruments/profiles').json()['profiles'] == []

    # Database-level composite FK prevents cross-owner binding or preference even bypassing HTTP layer
    tok = request_owner.set(None)
    try:
        with pytest.raises(IntegrityError):
            with Session.begin() as s:
                s.add(ProfileBinding(
                    owner_id=owner_b,
                    profile_id=legacy_pid,
                    asset_key='stock:US:USD:AMZN',
                    raw_symbol='AMZN',
                    is_active=True,
                    effective_from=now(),
                    effective_to=None,
                ))

        with pytest.raises(IntegrityError):
            with Session.begin() as s:
                s.add(ProfilePreference(
                    owner_id=owner_b,
                    profile_id=legacy_pid,
                    tags=['cross-owner'],
                    bookmarks=[],
                ))

        # Database-level partial unique index prevents 2 active bindings for same (owner_id, asset_key)
        with Session.begin() as s:
            second_prof = ResearchProfile(
                owner_id='legacy',
                display_name='Second Profile',
                asset_type='stock',
                market='US',
                currency='USD',
                raw_symbol='AMZN',
            )
            s.add(second_prof)
            s.flush()
            second_pid = second_prof.id

        with pytest.raises(IntegrityError):
            with Session.begin() as s:
                s.add(ProfileBinding(
                    owner_id='legacy',
                    profile_id=second_pid,
                    asset_key='stock:US:USD:AMZN',
                    raw_symbol='AMZN',
                    is_active=True,
                    effective_from=now(),
                    effective_to=None,
                ))

        # Inactive historical binding for same (owner_id, asset_key) IS allowed, while invalid active/window combo is rejected
        with Session.begin() as s:
            stamp = now()
            s.add(ProfileBinding(
                owner_id='legacy',
                profile_id=second_pid,
                asset_key='stock:US:USD:AMZN',
                raw_symbol='AMZN',
                is_active=False,
                effective_from=stamp,
                effective_to=stamp,
                reason='historical',
            ))

        with pytest.raises(IntegrityError):
            with Session.begin() as s:
                s.add(ProfileBinding(
                    owner_id='legacy',
                    profile_id=second_pid,
                    asset_key='stock:US:USD:OTHER',
                    raw_symbol='OTHER',
                    is_active=True,
                    effective_from=now(),
                    effective_to=now(),  # violates ck_profile_bindings_active_window
                ))
    finally:
        request_owner.reset(tok)


def test_migration_0004_idempotent_on_upgrade_and_legacy_create_all():
    mig = _load_migration_0004()

    # Downgrade refuses destructive table drop
    with pytest.raises(RuntimeError):
        mig.downgrade()

    # Scenario A: Upgrade from 0003 (pre-0004 tables exist, P0b tables do not), then re-run 0004 idempotently
    schema_a = 'test_mig0004_up_' + uuid4().hex
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA {schema_a}'))
    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL search_path TO {schema_a}'))
            pre_tables = [
                t for name, t in Base.metadata.tables.items()
                if name not in {
                    'research_profiles',
                    'profile_bindings',
                    'profile_preferences',
                    'news_items',
                    'research_events',
                    'research_event_evidences',
                    'profile_event_matches',
                    'profile_refresh_states',
                }
            ]
            Base.metadata.create_all(conn, tables=pre_tables)
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()
                # Re-running upgrade must be strictly idempotent
                mig.upgrade()

            insp = sa_inspect(conn)
            tables = set(insp.get_table_names())
            assert {'research_profiles', 'profile_bindings', 'profile_preferences'} <= tables
            rp_uqs = {tuple(u['column_names']) for u in insp.get_unique_constraints('research_profiles')}
            assert ('owner_id', 'id') in rp_uqs
            pb_fks = {
                (tuple(f['constrained_columns']), f['referred_table'], tuple(f['referred_columns']))
                for f in insp.get_foreign_keys('profile_bindings')
            }
            assert (('owner_id', 'profile_id'), 'research_profiles', ('owner_id', 'id')) in pb_fks
            pb_idx = {ix['name'] for ix in insp.get_indexes('profile_bindings')}
            assert 'uq_profile_bindings_owner_asset_active' in pb_idx
            pp_fks = {
                (tuple(f['constrained_columns']), f['referred_table'], tuple(f['referred_columns']))
                for f in insp.get_foreign_keys('profile_preferences')
            }
            assert (('owner_id', 'profile_id'), 'research_profiles', ('owner_id', 'id')) in pp_fks
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS {schema_a} CASCADE'))

    # Scenario B: Fresh DB where old 0001 ran Base.metadata.create_all, followed by 0004 upgrade x2
    schema_b = 'test_mig0004_fresh_' + uuid4().hex
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA {schema_b}'))
    try:
        with engine.begin() as conn:
            conn.execute(text(f'SET LOCAL search_path TO {schema_b}'))
            Base.metadata.create_all(conn)
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mig.upgrade()
                mig.upgrade()
            insp = sa_inspect(conn)
            assert {'research_profiles', 'profile_bindings', 'profile_preferences'} <= set(insp.get_table_names())
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS {schema_b} CASCADE'))
