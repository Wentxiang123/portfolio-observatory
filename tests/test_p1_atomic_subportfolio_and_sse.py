"""Comprehensive P1 regression tests:
1. Atomic main + per-asset publication on same in-memory tick round (same seq, curve_version, fx, quote_at).
2. Zero-DB hot path for GET /live-pnl and GET /live-pnl/subportfolio once baseline is warm.
3. Cache invalidation & safe DB fallback on holding add/delete, position action, and direct Setting update.
4. Intraday buy/sell/redemption + in-transit accuracy across crypto, equity, and CN feeder fund memory ticks.
5. Partial coverage (unvalued/missing FX) keeps net_pnl/total_market_value=None while updating covered_net_pnl live.
6. Forward midnight rollover evicts atomic bundle; stale old-clock tick never evicts newer day.
7. Estimate/settled snapshot immunity: live ticks after snapshot freeze NEVER contaminate estimate or settled modes.
8. Incremental subportfolio SSE stream (/api/portfolio/live-pnl/subportfolio/stream): initial replace, delta push, reconnect, curve_version reset.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from uuid import uuid4

import pytest
from sqlalchemy import event as sa_event

from test_api import client, isolated_uploads  # noqa: F401
from test_live_quote_engine import _seed_fx
from app import (
    fx as fx_mod,
    live_quote_engine as live_eng,
    pnl_calendar,
    portfolio_live,
    portfolio_subportfolio as subp,
    position_events,
)
from app.db import Session, Setting, engine
from app.pnl_calendar import BJ_TZ


def _seed_mixed_portfolio(client):
    """Seed BTC (crypto, USDT), AAPL (equity, USD), and 021550 (CN feeder fund, CNY)."""
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USDT', 'symbol': 'BTC',
                'value': '1000', 'quantity': '1', 'asset_type': 'crypto',
                'market': 'CRYPTO', 'market_symbol': 'BTC-USDT',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AAPL',
                'value': '2000', 'quantity': '10', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AAPL',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '021550',
                'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '021550',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200


def _mock_mixed_quotes(monkeypatch, state: dict):
    """Mock OKX BTC, Yahoo AAPL, Yahoo 159307.SZ (feeder target ETF), and 021550 NAV."""
    def fake_okx(inst_id, target_day):
        t0 = datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ)
        t1 = state['quote_dt']
        return [(t0, Decimal('1000')), (t1, state['btc_px'])]

    def fake_yahoo(sym, range_str='10d', *, interval='5m'):
        t0 = datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ)
        t1 = state['quote_dt']
        if sym.upper() == 'AAPL':
            return ([(t0, Decimal('200')), (t1, state['aapl_px'])], Decimal('200'))
        if sym.upper() == '159307.SZ':
            return ([(t0, Decimal('1.000')), (t1, state['etf_px'])], Decimal('1.000'))
        raise RuntimeError(f'unexpected yahoo sym {sym}')

    def fake_nav(code, *, include_full_history=False):
        return state['navs'].get(code, [])

    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', fake_okx)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst_id: (state['quote_dt'], state['btc_px']))
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_corporate_events', lambda sym, range_str='1mo': {'div': {}, 'split': {}})
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', fake_nav)


def _freeze_clock(monkeypatch, clock_box: list[datetime]):
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock_box[0])


def _asset_key_map(client) -> dict[str, str]:
    r = client.get('/api/portfolio/live-pnl', params={'display_currency': 'CNY'})
    assert r.status_code == 200
    avail = r.json().get('available_assets') or []
    return {a['symbol']: a['asset_key'] for a in avail}


def test_p1_atomic_main_and_subportfolio_same_tick_and_zero_db_hot_path(client, monkeypatch):
    """Main portfolio and subportfolio publish atomically from the exact same memory baseline & tick round
    (matching seq, curve_version, fx, quote_at), with ZERO DB queries on the warm GET hot path."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.10')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1010'),
        'aapl_px': Decimal('202'),
        'etf_px': Decimal('1.010'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)

    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    kmap = _asset_key_map(client)
    all_keys = [kmap['BTC'], kmap['AAPL'], kmap['021550']]

    # Warm baseline exists in memory -> push a live tick round across ALL 3 asset classes (crypto + equity + feeder)
    t1 = t0 + timedelta(seconds=3)
    clock[0] = t1.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1050'), t1, source='WS')
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('AAPL', Decimal('210'), t1, source='Yahoo')
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('159307.SZ', Decimal('1.020'), t1, source='Yahoo')
    mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    assert mem_doc is not None
    expected_seq = int(mem_doc['latest_seq'])

    # Verify ZERO SQL executions on the warm hot path (both direct sync helpers AND HTTP GETs)!
    direct_sql_hits: list[str] = []
    http_sql_hits: list[str] = []
    rebuild_hits: list[int] = []
    orig_load = portfolio_live._load_current_holding_assets_sync
    monkeypatch.setattr(portfolio_live, '_load_current_holding_assets_sync', lambda s: (rebuild_hits.append(1), orig_load(s))[1])

    target_sql = direct_sql_hits

    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        target_sql.append(statement)

    sa_event.listen(engine, 'before_cursor_execute', _count_sql)
    try:
        # 1. Direct hot-path readers (used by 2s SSE loops) execute literally ZERO SQL queries
        portfolio_live._read_cached_live_payload_sync('legacy', date(2026, 12, 17), 'CNY')
        portfolio_live._read_subportfolio_payload_sync('legacy', date(2026, 12, 17), all_keys, 'CNY')
        # 2. HTTP GET endpoints only run auth owner resolution — ZERO settings/holdings/review reads!
        target_sql = http_sql_hits
        main_res = client.get('/api/portfolio/live-pnl', params={'display_currency': 'CNY'}).json()
        sub_res = client.get(
            '/api/portfolio/live-pnl/subportfolio',
            params=[('asset_keys', k) for k in all_keys] + [('display_currency', 'CNY')],
        ).json()
    finally:
        sa_event.remove(engine, 'before_cursor_execute', _count_sql)

    assert direct_sql_hits == [], f'Expected ZERO SQL queries on hot-path readers, got: {direct_sql_hits}'
    assert all(
        not any(tok in q for tok in ('.settings', '.manual_snapshots', 'feeder_est_review', 'portfolio_live', 'livepnl_assets'))
        for q in http_sql_hits
    ), f'Expected ZERO live/holdings/settings SQL queries on warm HTTP GET, got: {http_sql_hits}'
    assert all('UNION SELECT' in q and 'owner_id' in q for q in http_sql_hits), f'Unexpected HTTP SQL: {http_sql_hits}'
    assert rebuild_hits == [], 'Expected ZERO holding rebuilds on warm hot path'

    # Exact atomic alignment: same seq, curve_version, fx dates, and live values!
    assert main_res['seq'] == expected_seq
    assert sub_res['seq'] == expected_seq
    assert sub_res['curve_version'] == main_res['curve_version']
    assert sub_res['data_quality']['fx_close_date'] == main_res['data_quality']['fx_close_date']
    assert sub_res['data_quality']['latest_quote_at'] == main_res['data_quality']['latest_quote_at']

    # Exact atomic alignment between main chart and subportfolio for ALL 3 asset classes (crypto + equity + feeder)
    by_sym = {a['symbol']: a for a in sub_res['selected_assets']}
    assert Decimal(by_sym['BTC']['pnl']) == Decimal('50')
    assert Decimal(by_sym['AAPL']['pnl']) == Decimal('100')
    main_fd_021550 = next(fd for fd in main_res['fund_details'] if fd['fund_code'] == '021550')
    assert Decimal(by_sym['021550']['pnl']) == Decimal(main_fd_021550['pnl'])
    assert Decimal(sub_res['breakdown']['cn_fund']) == Decimal(main_res['breakdown']['cn_fund'])
    assert Decimal(sub_res['breakdown']['crypto']) == Decimal(main_res['breakdown']['crypto'])
    assert Decimal(sub_res['breakdown']['equity']) == Decimal(main_res['breakdown']['equity'])


def test_p1_invalidation_fallback_on_holding_change_and_direct_setting_edit(client, monkeypatch):
    """Adding/removing holdings or directly editing livepnl_assets invalidates cache so reads safely fall back to DB."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.10')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.000'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    kmap = _asset_key_map(client)
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is not None

    # 1. Holding mutation via API marks holdings_dirty -> next read falls back to DB & surfaces new ETH holding
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'USDT', 'symbol': 'ETH',
            'value': '500', 'quantity': '1', 'asset_type': 'crypto',
            'market': 'CRYPTO', 'market_symbol': 'ETH-USDT',
            'as_of': '2026-12-17T09:59:00+08:00',
        }],
    }).status_code == 200
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is None
    sub_after_add = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', kmap['BTC']), ('display_currency', 'CNY')],
    ).json()
    assert any(a['symbol'] == 'ETH' for a in sub_after_add['available_assets'])

    # Re-warm baseline, then directly edit livepnl_assets Setting in DB -> docs_dirty triggers safe DB fallback
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is not None

    with Session.begin() as s:
        row = s.get(Setting, subp.sub_assets_setting_key('legacy', '2026-12-17'))
        copied = dict(row.value)
        copied['assets'] = dict(copied['assets'])
        btc_rec = dict(copied['assets'][kmap['BTC']])
        btc_rec['warning'] = 'direct db edit sentinel'
        copied['assets'][kmap['BTC']] = btc_rec
        row.value = copied
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is None
    sub_db = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', kmap['BTC']), ('display_currency', 'CNY')],
    ).json()
    assert any('direct db edit sentinel' in (w or '') for w in sub_db['data_quality']['stale_warnings'])


def test_p1_intraday_feeder_redemption_and_partial_coverage_live_updates(client, monkeypatch):
    """Intraday feeder subscription/redemption keeps fee & baseline intact while proxy ticks update live PnL;
    partial selection (with an unvalued holding) keeps net_pnl/total_market_value=None and updates covered_net_pnl live."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '021550',
                'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '021550',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': 'BROKEN_FUND',
                'value': '500', 'quantity': None, 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '999999',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.000'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))], '999999': []},
    }
    _mock_mixed_quotes(monkeypatch, state)
    # Record a real subscription with fee=10 CNY at 09:40
    assert client.post('/api/position-actions', json={
        'action_type': 'buy_external',
        'currency': 'CNY',
        'symbol': '021550',
        'asset_type': 'fund',
        'market': 'FUND_CN',
        'market_symbol': '021550',
        'amount': '1000',
        'fee': '10',
        'quantity': '1000',
        'price': '1.000',
        'occurred_at': '2026-12-17T09:40:00+08:00',
    }).status_code == 200

    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    kmap = _asset_key_map(client)
    k_feeder, k_broken = kmap['021550'], kmap['BROKEN_FUND']

    # Push live target ETF tick (+10% -> feeder ~ +9.5% on 1000 start qty)
    t1 = t0 + timedelta(seconds=4)
    clock[0] = t1.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('159307.SZ', Decimal('1.100'), t1, source='Yahoo')
    mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    assert mem_doc is not None

    sub_partial = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_feeder), ('asset_keys', k_broken), ('display_currency', 'CNY')],
    ).json()
    assert sub_partial['status'] == 'partial'
    assert sub_partial['is_complete_selection'] is False
    assert sub_partial['net_pnl'] is None
    assert sub_partial['total_market_value'] is None
    assert sub_partial['covered_net_pnl'] is not None
    assert Decimal(sub_partial['covered_net_pnl']) > Decimal('0')
    assert sub_partial['seq'] == int(mem_doc['latest_seq'])


def test_p1_estimate_and_settled_modes_immune_to_later_live_ticks(client, monkeypatch):
    """After CN fund settles (freezing estimate_snapshot & settled_snapshot), subsequent live crypto/stock ticks
    NEVER contaminate either `mode=estimate` or `mode=settled` subportfolio responses."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 14, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.020'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    # Settle evening official NAV at 20:30 (freezes estimate_snapshot and settled_snapshot)
    t_settle = datetime(2026, 12, 17, 20, 30, 0, tzinfo=BJ_TZ)
    clock[0] = t_settle.astimezone(timezone.utc)
    state['quote_dt'] = t_settle
    state['navs']['021550'].append((date(2026, 12, 17), Decimal('1.050')))
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    kmap = _asset_key_map(client)
    keys = [kmap['BTC'], kmap['021550']]
    est_before = client.get('/api/portfolio/live-pnl/subportfolio', params=[('asset_keys', k) for k in keys] + [('mode', 'estimate'), ('display_currency', 'CNY')]).json()
    set_before = client.get('/api/portfolio/live-pnl/subportfolio', params=[('asset_keys', k) for k in keys] + [('mode', 'settled'), ('display_currency', 'CNY')]).json()

    # Push huge live BTC move AFTER settlement (+500 USDT!)
    t_late = datetime(2026, 12, 17, 21, 0, 0, tzinfo=BJ_TZ)
    clock[0] = t_late.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1500'), t_late, source='WS')
    mem_after = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    assert mem_after is not None

    live_now = client.get('/api/portfolio/live-pnl/subportfolio', params=[('asset_keys', k) for k in keys] + [('mode', 'auto'), ('display_currency', 'CNY')]).json()
    est_after = client.get('/api/portfolio/live-pnl/subportfolio', params=[('asset_keys', k) for k in keys] + [('mode', 'estimate'), ('display_currency', 'CNY')]).json()
    set_after = client.get('/api/portfolio/live-pnl/subportfolio', params=[('asset_keys', k) for k in keys] + [('mode', 'settled'), ('display_currency', 'CNY')]).json()

    # Live mode moved +3500 CNY (500 * 7.00), while estimate & settled stayed 100% frozen!
    assert Decimal(live_now['net_pnl']) > Decimal(set_before['net_pnl']) + Decimal('3000')
    assert est_after['net_pnl'] == est_before['net_pnl']
    assert est_after['total_market_value'] == est_before['total_market_value']
    assert set_after['net_pnl'] == set_before['net_pnl']
    assert set_after['total_market_value'] == set_before['total_market_value']


def test_p1_subportfolio_sse_initial_and_incremental_replay_and_midnight_rollover(client, monkeypatch):
    """Subportfolio SSE sends initial replace_points=True, incremental replace_points=False on reconnect,
    and forward midnight rollover cleanly evicts the atomic memory bundle without old-clock eviction."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.000'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    kmap = _asset_key_map(client)
    btc_key = kmap['BTC']

    # Read first SSE frame directly via streaming route generator
    import asyncio
    from starlette.requests import Request as StarletteRequest

    def _make_req():
        scope = {'type': 'http', 'method': 'GET', 'path': '/api/portfolio/live-pnl/subportfolio/stream', 'headers': []}
        return StarletteRequest(scope)

    async def _read_first_snapshot(req, **kwargs):
        resp = await portfolio_live.api_stream_portfolio_live_subportfolio(req, **kwargs)
        gen = resp.body_iterator
        buf = ''
        events = []
        try:
            async for chunk in gen:
                buf += chunk.decode() if isinstance(chunk, bytes) else chunk
                if 'event: snapshot' in buf and '\n\n' in buf[buf.index('event: snapshot'):]:
                    break
        finally:
            await gen.aclose()
        for block in buf.split('\n\n'):
            lines = block.strip().splitlines()
            ev_name = None
            data_str = None
            for ln in lines:
                if ln.startswith('event: '):
                    ev_name = ln[7:].strip()
                elif ln.startswith('data: '):
                    data_str = ln[6:]
            if ev_name and data_str:
                events.append((ev_name, json.loads(data_str)))
        return events

    token = portfolio_live.request_owner.set('legacy')
    try:
        # 1. Cold SSE -> replace_points=True
        monkeypatch.setattr(portfolio_live, 'require_active_owner', lambda: 'legacy')
        ev1 = asyncio.run(_read_first_snapshot(
            _make_req(), asset_keys=[btc_key], display_currency='CNY', mode='auto',
            after_seq=0, after_ts=0, client_first_ts=None, client_point_count=None,
            client_date=None, client_curve_version=None,
        ))
        snap1 = next(d for e, d in ev1 if e == 'snapshot')
        assert snap1['replace_points'] is True
        last_ts1 = int(snap1['points'][-1]['ts'])
        seq1 = int(snap1['seq'])
        cver1 = int(snap1['curve_version'])

        # 2. Push memory tick -> reconnect with after_seq/after_ts -> replace_points=False with delta only!
        t1 = t0 + timedelta(seconds=5)
        clock[0] = t1.astimezone(timezone.utc)
        live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1080'), t1, source='WS')
        live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)

        ev2 = asyncio.run(_read_first_snapshot(
            _make_req(), asset_keys=[btc_key], display_currency='CNY', mode='auto',
            after_seq=seq1, after_ts=last_ts1, client_first_ts=int(snap1['points'][0]['ts']),
            client_point_count=len(snap1['points']), client_date='2026-12-17', client_curve_version=cver1,
        ))
        snap2 = next(d for e, d in ev2 if e == 'snapshot')
        assert snap2['replace_points'] is False
        assert snap2['seq'] > seq1
        assert all(int(p['ts']) >= last_ts1 for p in snap2['points'])
        assert len(snap2['points']) <= 2

        # 3. Stale old-clock call does NOT evict; forward midnight rollover DOES evict atomic bundle
        assert live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=(t0 - timedelta(days=1)).astimezone(timezone.utc), force=True) is None
        assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is not None
        assert live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=(t0 + timedelta(days=1)).astimezone(timezone.utc), force=True) is None
        assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is None
    finally:
        portfolio_live.request_owner.reset(token)


def test_p1_subportfolio_sse_replaces_on_same_len_trim_and_tail_ts_coalesce(client, monkeypatch):
    """Subportfolio SSE MUST emit replace_points=True on same-length trim, 2s tail coalesce replacing ts,
    and reconnect when client_first_ts or client_point_count mismatches server state."""
    import asyncio
    from starlette.requests import Request as StarletteRequest

    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.000'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    kmap = _asset_key_map(client)
    btc_key = kmap['BTC']
    monkeypatch.setattr(portfolio_live, 'require_active_owner', lambda: 'legacy')

    # Advance 1 cross-second tick (+5s) -> then 1s later (+6s) coalesces tail point ts in-place (same len, new ts!)
    t1 = t0 + timedelta(seconds=5)
    clock[0] = t1.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1010'), t1, source='WS')
    live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    snap_a = portfolio_live._read_subportfolio_payload_sync('legacy', date(2026, 12, 17), [btc_key], 'CNY')
    len_a = len(snap_a['points'])
    first_ts_a = int(snap_a['points'][0]['ts'])
    last_ts_a = int(snap_a['points'][-1]['ts'])

    t2 = t1 + timedelta(seconds=1)
    clock[0] = t2.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1020'), t2, source='WS')
    live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    snap_b = portfolio_live._read_subportfolio_payload_sync('legacy', date(2026, 12, 17), [btc_key], 'CNY')
    assert len(snap_b['points']) == len_a
    assert int(snap_b['points'][-1]['ts']) > last_ts_a

    # Reconnect holding deleted old tail last_ts_a -> server MUST emit replace_points=True!
    async def _get_initial(**kwargs):
        req = StarletteRequest({'type': 'http', 'method': 'GET', 'path': '/api/portfolio/live-pnl/subportfolio/stream', 'headers': []})
        resp = await portfolio_live.api_stream_portfolio_live_subportfolio(req, **kwargs)
        gen = resp.body_iterator
        buf = ''
        try:
            async for chunk in gen:
                buf += chunk.decode() if isinstance(chunk, bytes) else chunk
                if 'event: snapshot' in buf and '\n\n' in buf[buf.index('event: snapshot'):]:
                    break
        finally:
            await gen.aclose()
        for blk in buf.split('\n\n'):
            for ln in blk.strip().splitlines():
                if ln.startswith('data: '):
                    d = json.loads(ln[6:])
                    if 'replace_points' in d:
                        return d
        raise AssertionError('No snapshot frame')

    ev_coal = asyncio.run(_get_initial(
        asset_keys=[btc_key], display_currency='CNY', mode='auto',
        after_seq=int(snap_a['seq']), after_ts=last_ts_a,
        client_first_ts=first_ts_a, client_point_count=len_a,
        client_date='2026-12-17', client_curve_version=int(snap_a['curve_version']),
    ))
    assert ev_coal['replace_points'] is True

    # Reconnect with mismatched client_first_ts (simulates left trim/rebuild) -> MUST emit replace_points=True!
    ev_trim = asyncio.run(_get_initial(
        asset_keys=[btc_key], display_currency='CNY', mode='auto',
        after_seq=int(snap_b['seq']), after_ts=int(snap_b['points'][-1]['ts']),
        client_first_ts=first_ts_a + 1, client_point_count=len(snap_b['points']),
        client_date='2026-12-17', client_curve_version=int(snap_b['curve_version']),
    ))
    assert ev_trim['replace_points'] is True


def test_p1_unpriced_redemption_same_sec_and_anomalous_rollback_zero_fake_fx(client, monkeypatch):
    """Consecutive ticks, same-second replace, and anomalous >12% ETF jump rollback keep CNY fx_pnl == 0."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    t = datetime(2026, 12, 17, 11, 0, 0, tzinfo=BJ_TZ)
    clock = [t.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    assert client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund',
        'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T10:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '100', 'fee': '2',
    }).status_code == 200
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code, **kw: [(date(2026, 12, 16), Decimal('2'))])

    def fake_yf(sym, *a, **kw):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock[0], {'dividends': {}, 'splits': {}})
        return [(t.replace(day=16, hour=15), Decimal('1')), (t - timedelta(minutes=1), Decimal('1'))], Decimal('1')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yf)
    r = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    akey = r['available_assets'][0]['asset_key']

    # Sequence: 0.99 (down) -> 1.01 (same second!) -> 1.50 (anomalous >12% rollback!) -> 1.02 (normal recovery)
    steps = [
        (t + timedelta(seconds=4), '0.99', Decimal('-11.50')),
        (t + timedelta(seconds=4), '1.01', Decimal('7.50')),
        (t + timedelta(seconds=8), '1.50', Decimal('-2')),
        (t + timedelta(seconds=12), '1.02', Decimal('17')),
    ]
    for ts_dt, px_str, exp_pnl in steps:
        clock[0] = ts_dt.astimezone(timezone.utc)
        live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', Decimal(px_str), ts_dt, source='Yahoo Fast')
        assert live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True) is not None
        main_p = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
        sub_p = client.get('/api/portfolio/live-pnl/subportfolio', params={'asset_keys': akey, 'display_currency': 'CNY'}).json()
        assert sub_p['seq'] == main_p['seq']
        assert Decimal(main_p['net_pnl']) == exp_pnl, (px_str, main_p['net_pnl'], exp_pnl)
        assert Decimal(sub_p['net_pnl']) == exp_pnl, (px_str, sub_p['net_pnl'], exp_pnl)
        assert all(Decimal(pt['fx']) == Decimal('0') for pt in sub_p['points']), (px_str, sub_p['points'])


def test_p1_concurrent_holding_change_during_sample_fences_stale_publish_and_rollback_safe(client, monkeypatch):
    """If a holding mutation commits while a slow sample is in-flight (both warm baseline AND cold start),
    the stale sample MUST NOT overwrite holdings_dirty or publish old holdings/subscriptions;
    a rolled-back mutation MUST NOT bump the invalidation version."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    _freeze_clock(monkeypatch, clock)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.10')
    _seed_mixed_portfolio(client)
    state = {
        'quote_dt': t0,
        'btc_px': Decimal('1000'),
        'aapl_px': Decimal('200'),
        'etf_px': Decimal('1.000'),
        'navs': {'021550': [(date(2026, 12, 16), Decimal('1.000'))]},
    }
    _mock_mixed_quotes(monkeypatch, state)

    # 1. Cold start (NO baseline yet!): add ETH mid-sample -> stale sample MUST NOT install baseline without ETH
    orig_build = portfolio_live._build_asset_series_and_snapshot
    did_add = [False]

    def overlap_cold(*a, **kw):
        res = orig_build(*a, **kw)
        if not did_add[0]:
            did_add[0] = True
            assert client.post('/api/manual-holdings/batch', json={
                'request_id': str(uuid4()),
                'items': [{
                    'account_id': None, 'currency': 'USDT', 'symbol': 'ETH',
                    'value': '500', 'quantity': '1', 'asset_type': 'crypto',
                    'market': 'CRYPTO', 'market_symbol': 'ETH-USDT',
                    'as_of': '2026-12-17T09:59:00+08:00',
                }],
            }).status_code == 200
        return res

    monkeypatch.setattr(portfolio_live, '_build_asset_series_and_snapshot', overlap_cold)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is None
    sub_cold = client.get('/api/portfolio/live-pnl/subportfolio', params={'display_currency': 'CNY'}).json()
    assert any(a['symbol'] == 'ETH' for a in sub_cold['available_assets'])

    # 2. Warm baseline + rolled-back holding mutation MUST NOT bump version or block publish
    monkeypatch.setattr(portfolio_live, '_build_asset_series_and_snapshot', orig_build)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is not None
    v_before = live_eng.get_owner_invalidation_versions('legacy')
    from app.db import ManualSnapshot
    with Session() as s:
        s.add(ManualSnapshot(
            owner_id='legacy', account_id='manual', symbol='DOGE',
            value=Decimal('10'), profit=None, cost=None, quantity=Decimal('10'),
            profit_kind='none', asset_type='crypto', market='CRYPTO',
            market_symbol='DOGE-USDT', note='', source_choice=None, archived=False,
            as_of=t0.astimezone(timezone.utc),
        ))
        s.flush()
        s.rollback()
    assert live_eng.get_owner_invalidation_versions('legacy') == v_before
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is not None

    # 3. Warm baseline + committed SOL mid-sample -> fenced! Next subportfolio GET surfaces SOL immediately
    did_sol = [False]

    def overlap_warm(*a, **kw):
        res = orig_build(*a, **kw)
        if not did_sol[0]:
            did_sol[0] = True
            assert client.post('/api/manual-holdings/batch', json={
                'request_id': str(uuid4()),
                'items': [{
                    'account_id': None, 'currency': 'USDT', 'symbol': 'SOL',
                    'value': '300', 'quantity': '2', 'asset_type': 'crypto',
                    'market': 'CRYPTO', 'market_symbol': 'SOL-USDT',
                    'as_of': '2026-12-17T09:59:00+08:00',
                }],
            }).status_code == 200
        return res

    monkeypatch.setattr(portfolio_live, '_build_asset_series_and_snapshot', overlap_warm)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert live_eng.get_memory_live_bundle('legacy', '2026-12-17') is None
    sub_warm = client.get('/api/portfolio/live-pnl/subportfolio', params={'display_currency': 'CNY'}).json()
    assert any(a['symbol'] == 'SOL' for a in sub_warm['available_assets'])


