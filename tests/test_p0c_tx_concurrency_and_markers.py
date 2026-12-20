"""Regression tests for P0-C: transactional atomicity, post-commit publication, concurrency/generation guards,
marker/multi-event/gap preservation across same-second refreshes, and FIFO 60-point memory tail trimming.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier, Event, Thread
from uuid import uuid4

import pytest

from test_api import client, isolated_uploads  # noqa: F401
from test_live_quote_engine import _seed_fx
from app import fx as fx_mod, live_quote_engine as live_eng, pnl_calendar, portfolio_live, portfolio_subportfolio as subp, position_events
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ


def _seed_btc_holding(client):
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'USDT', 'symbol': 'BTC',
            'value': '1000', 'quantity': '1', 'asset_type': 'crypto',
            'market': 'CRYPTO', 'market_symbol': 'BTC-USDT',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200


def _mock_btc_quotes(monkeypatch, price_box: dict[str, Decimal]):
    def fake_okx(inst_id, target_day):
        t0 = datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ)
        t1 = datetime(2026, 12, 17, 10, 0, tzinfo=BJ_TZ)
        return [(t0, Decimal('1000')), (t1, price_box['p'])]

    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', fake_okx)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst_id: (pnl_calendar.bj_now(), price_box['p']))


def test_p0c_per_asset_failure_rolls_back_main_doc_and_blocks_publish(client, monkeypatch):
    """If per-asset persistence fails inside sample_and_persist_live_day, exception propagates,
    BOTH main doc and sub_doc roll back in DB, and memory baseline/subscriptions/SSE are NEVER published."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t0.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)
    _mock_btc_quotes(monkeypatch, {'p': Decimal('1050')})

    sse_events: list[tuple[str, dict]] = []
    monkeypatch.setattr(portfolio_live, '_notify_subscribers', lambda owner, ev: sse_events.append((owner, ev)))

    def boom(*args, **kwargs):
        raise RuntimeError('simulated sub-asset failure')

    monkeypatch.setattr(subp, 'persist_per_asset_live_day', boom)

    with pytest.raises(RuntimeError, match='simulated sub-asset failure'):
        with Session.begin() as s:
            portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    # DB rolled back completely for BOTH main doc and per-asset doc
    with Session() as s:
        assert s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17')) is None
        assert s.get(Setting, subp.sub_assets_setting_key('legacy', '2026-12-17')) is None

    # Zero memory baseline, zero watched subscriptions, zero SSE
    assert live_eng.get_memory_live_doc('legacy', '2026-12-17') is None
    assert 'legacy' not in live_eng._OWNER_BASELINES
    okx_all, yf_all, _ = live_eng.LIVE_QUOTE_HUB.get_all_watched()
    assert not okx_all and not yf_all
    assert sse_events == []


def test_p0c_commit_failure_retry_reused_session_and_savepoints(client, monkeypatch):
    """Baseline/subscriptions/SSE wait for outermost commit: commit failure & savepoint rollback publish nothing,
    reused session retry publishes once, and nested savepoint release defers until outer commit."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    clock = [datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)
    px = {'p': Decimal('1010')}
    _mock_btc_quotes(monkeypatch, px)

    sse_events: list[dict] = []
    monkeypatch.setattr(portfolio_live, '_notify_subscribers', lambda owner, ev: sse_events.append(ev))

    with Session() as s:
        # 1. Commit failure -> rollback -> ZERO baseline, watch symbols, or SSE
        orig_commit = s.commit
        fail_flag = {'fail': True}

        def guarded_commit():
            if fail_flag['fail']:
                raise RuntimeError('db commit failed')
            return orig_commit()

        s.commit = guarded_commit  # type: ignore[method-assign]
        s.begin()
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
        # Before commit: nothing published yet!
        assert 'legacy' not in live_eng._OWNER_BASELINES
        assert sse_events == []
        with pytest.raises(RuntimeError, match='db commit failed'):
            s.commit()
        s.rollback()
        assert 'legacy' not in live_eng._OWNER_BASELINES
        assert sse_events == []
        okx_w, _, _ = live_eng.LIVE_QUOTE_HUB.get_all_watched()
        assert not okx_w

        # 2. Retry on the SAME reused session -> succeeds on commit!
        fail_flag['fail'] = False
        clock[0] = clock[0] + timedelta(seconds=5)
        px['p'] = Decimal('1020')
        s.begin()
        doc1 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
        assert 'legacy' not in live_eng._OWNER_BASELINES  # Still unpublished prior to commit
        s.commit()

        assert len(sse_events) == 1
        assert sse_events[0]['seq'] == doc1['latest_seq']
        assert live_eng._OWNER_BASELINES['legacy'].base_seq == doc1['latest_seq']
        okx_w, _, _ = live_eng.LIVE_QUOTE_HUB.get_all_watched()
        assert 'BTC-USDT' in okx_w

        # 3. Savepoints on SAME reused session: rolled-back savepoint discarded, released savepoint waits for outer commit!
        sse_events.clear()
        s.begin()
        try:
            with s.begin_nested():
                clock[0] = clock[0] + timedelta(seconds=5)
                px['p'] = Decimal('1030')
                portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
                raise ValueError('abort inner savepoint')
        except ValueError:
            pass

        with s.begin_nested():
            clock[0] = clock[0] + timedelta(seconds=5)
            px['p'] = Decimal('1040')
            doc_sp = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
        # Inner savepoint released, outer txn NOT committed yet -> ZERO new SSE, baseline still doc1!
        assert sse_events == []
        assert live_eng._OWNER_BASELINES['legacy'].base_seq == doc1['latest_seq']

        s.commit()
        assert len(sse_events) == 1
        assert sse_events[0]['seq'] == doc_sp['latest_seq']
        assert live_eng._OWNER_BASELINES['legacy'].base_seq == doc_sp['latest_seq']
        assert Decimal(live_eng._OWNER_BASELINES['legacy'].stored_doc['per_currency']['USDT']['closing_total']) == Decimal('1040')


def test_p0c_expired_concurrent_commit_and_same_gen_recompute_races(client, monkeypatch):
    """Reject stale/expired DB commits, out-of-order baseline registration, cross-generation recomputes,
    and same-generation concurrent recompute overwrites while keeping seq strictly monotonic."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    base_t = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: base_t.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)

    # Seed initial committed baseline (seq >= 2)
    t_prev = datetime(2026, 12, 16, 23, 55, 0, tzinfo=BJ_TZ)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', lambda inst, d: [(t_prev, Decimal('1000')), (base_t, Decimal('1000'))])
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst: (base_t, Decimal('1000')))
    with Session.begin() as s:
        doc0 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    seq0 = int(doc0['latest_seq'])

    # 1. Expired concurrent DB commit race: Slow thread A enters quote fetch while fast thread B commits seq0+1
    a_in_fetch = Event()
    b_done = Event()
    sse_log: list[dict] = []
    monkeypatch.setattr(portfolio_live, '_notify_subscribers', lambda owner, ev: sse_log.append(ev))

    orig_eval = portfolio_live._build_asset_series_and_snapshot

    def race_eval(session, owner, target_day, holding_view, manual_history, *, force_live=False, allow_network=True):
        res = orig_eval(session, owner, target_day, holding_view, manual_history, force_live=force_live, allow_network=allow_network)
        if session.info.get('race_tag') == 'slow_A':
            a_in_fetch.set()
            assert b_done.wait(timeout=5.0)
        return res

    monkeypatch.setattr(portfolio_live, '_build_asset_series_and_snapshot', race_eval)

    def slow_a_fn():
        t_a = base_t + timedelta(seconds=10)
        with Session.begin() as s_a:
            s_a.info['race_tag'] = 'slow_A'
            monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst: (t_a, Decimal('999')))
            return portfolio_live.sample_and_persist_live_day(s_a, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    result_a: dict[str, dict] = {}
    th_a = Thread(target=lambda: result_a.__setitem__('doc', slow_a_fn()))
    th_a.start()
    assert a_in_fetch.wait(timeout=5.0)

    # Fast B runs & commits higher price 1200 -> advances seq and baseline generation
    t_b = base_t + timedelta(seconds=20)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_b.astimezone(timezone.utc))
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst: (t_b, Decimal('1200')))
    with Session.begin() as s_b:
        doc_b = portfolio_live.sample_and_persist_live_day(s_b, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    b_done.set()
    th_a.join(timeout=5.0)

    # Slow A did NOT overwrite B in DB, memory baseline, or emit stale SSE!
    assert int(result_a['doc']['latest_seq']) == int(doc_b['latest_seq'])
    assert Decimal(result_a['doc']['per_currency']['USDT']['closing_total']) == Decimal('1200')
    assert len(sse_log) == 1
    assert Decimal(live_eng._OWNER_BASELINES['legacy'].stored_doc['per_currency']['USDT']['closing_total']) == Decimal('1200')

    # Direct stale register_owner_baseline call rejected cleanly
    assert live_eng.register_owner_baseline(
        'legacy', '2026-12-17', doc0,
        live_assets=[], okx_insts={'ETH-USDT'}, yahoo_syms=set(), yahoo_markets={},
        sample_started_at_utc=(base_t - timedelta(minutes=5)).astimezone(timezone.utc),
    ) is False
    okx_w, _, _ = live_eng.LIVE_QUOTE_HUB.get_all_watched()
    assert okx_w == {'BTC-USDT'}  # Stale ETH-USDT watch rejected!

    # 2. Same-curve_version cross-generation & same-generation recompute race
    # Pause recompute Thread 1 right before acquiring final _MEM_LOCK CAS check (by wrapping live_eng.cal._fmt_money or copy)
    monkeypatch.setattr(portfolio_live, '_build_asset_series_and_snapshot', orig_eval)
    t_tick = t_b + timedelta(seconds=3)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1210'), t_tick, source='WS', mode='websocket')
    t1_ready = Event()
    t1_go = Event()
    orig_deepcopy = live_eng.copy.deepcopy

    def paused_deepcopy(obj):
        res = orig_deepcopy(obj)
        # First outer out_doc copy inside recompute pauses once on the racing thread
        if isinstance(obj, dict) and obj.get('schema') == 1 and not t1_ready.is_set() and obj is live_eng._OWNER_BASELINES['legacy'].stored_doc:
            t1_ready.set()
            assert t1_go.wait(timeout=5.0)
        return res

    monkeypatch.setattr(live_eng.copy, 'deepcopy', paused_deepcopy)
    out_race1: list = []
    th1 = Thread(target=lambda: out_race1.append(live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t_tick.astimezone(timezone.utc), force=True)))
    th1.start()
    assert t1_ready.wait(timeout=5.0)

    # Restore deepcopy so Thread 2 races ahead on SAME baseline generation & commits newer price 1250
    monkeypatch.setattr(live_eng.copy, 'deepcopy', orig_deepcopy)
    t_tick2 = t_b + timedelta(seconds=5)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1250'), t_tick2, source='WS', mode='websocket')
    doc_fast = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t_tick2.astimezone(timezone.utc), force=True)
    assert doc_fast is not None
    assert Decimal(doc_fast['per_currency']['USDT']['closing_total']) == Decimal('1250')

    # Let stalled Thread 1 finish: MUST be rejected (`None`) and MUST NOT clobber 1250 or seq!
    t1_go.set()
    th1.join(timeout=5.0)
    assert out_race1 == [None]
    mem_now = live_eng.get_memory_live_doc('legacy', '2026-12-17')
    assert mem_now is not None
    assert mem_now['latest_seq'] == doc_fast['latest_seq'] > seq0
    assert Decimal(mem_now['per_currency']['USDT']['closing_total']) == Decimal('1250')


def test_p0c_same_second_markers_multi_events_gap_and_strict_ts(client, monkeypatch):
    """Same-second and rapid refreshes preserve markers, multi-events (NAV settlement + FX reconcile + 2nd fund),
    gap boundaries, and maintain strictly increasing unique point timestamps across DB and memory."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007466',
                'value': '1000', 'quantity': '500', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007466',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007169',
                'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007169',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    navs = {
        '007466': [(date(2026, 12, 16), Decimal('2.00'))],
        '007169': [(date(2026, 12, 16), Decimal('1.00'))],
    }
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: list(navs[code]))
    px_etf = {'p': Decimal('1.01')}
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (
        [(datetime(2026, 12, 16, 15, 0, tzinfo=BJ_TZ), Decimal('1.00')), (clock[0].astimezone(BJ_TZ), px_etf['p'])],
        Decimal('1.00'),
    ))

    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    # Create a real 20-min active gap in CN session (10:00 -> 10:20) -> gap_before=True!
    t_gap = datetime(2026, 12, 17, 10, 20, 0, tzinfo=BJ_TZ)
    clock[0] = t_gap.astimezone(timezone.utc)
    px_etf['p'] = Decimal('1.02')
    with Session.begin() as s:
        doc_gap = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert doc_gap['points'][-1]['gap_before'] is True

    # Same-second rapid refresh right on gap boundary MUST NOT overwrite or lose gap_before=True!
    px_etf['p'] = Decimal('1.03')
    with Session.begin() as s:
        doc_after_gap = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    pts_g = doc_after_gap['points']
    assert any(p.get('gap_before') is True and int(p['ts']) == int(t_gap.timestamp()) for p in pts_g)
    assert all(int(pts_g[i]['ts']) < int(pts_g[i + 1]['ts']) for i in range(len(pts_g) - 1))

    # Multi-event in same evening second: Fund 1 NAV settlement + FX rate change -> BOTH markers kept with unique ts
    t_eve = datetime(2026, 12, 17, 20, 30, 0, tzinfo=BJ_TZ)
    clock[0] = t_eve.astimezone(timezone.utc)
    navs['007466'].append((date(2026, 12, 17), Decimal('2.05')))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.05')
    with Session.begin() as s:
        doc_ev1 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    kinds = [m['kind'] for m in doc_ev1['markers']]
    assert 'nav_settlement' in kinds and 'fx_reconcile' in kinds

    # Second fund settles in the EXACT SAME second -> preserves all prior events at ts<=t_eve (zero future timestamps)
    navs['007169'].append((date(2026, 12, 17), Decimal('1.01')))
    with Session.begin() as s:
        doc_ev2 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    pts_e = doc_ev2['points']
    markers_ev2 = doc_ev2.get('markers') or []
    assert len(markers_ev2) >= 3
    assert all(int(p['ts']) <= int(t_eve.timestamp()) for p in pts_e)
    assert int(pts_e[-1]['ts']) == int(t_eve.timestamp())
    last_mk = pts_e[-1].get('marker') or {}
    assert len(last_mk.get('events') or []) >= 3
    assert all(int(pts_e[i]['ts']) < int(pts_e[i + 1]['ts']) for i in range(len(pts_e) - 1))
    assert any(p.get('gap_before') is True for p in pts_e)


def test_p0c_60_point_memory_trim_evicts_oldest_ordinary_and_preserves_baseline(client, monkeypatch):
    """60-point in-memory tail trimming strictly evicts oldest ordinary memory points FIFO,
    never touches persisted baseline points, markers, or gap boundaries, and prevents same-second overwrite."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t0.astimezone(timezone.utc))

    ts0 = int(datetime(2026, 12, 17, 0, 0, 0, tzinfo=BJ_TZ).timestamp())
    ts1 = int(datetime(2026, 12, 17, 9, 40, 0, tzinfo=BJ_TZ).timestamp())
    ts2 = int(t0.timestamp())
    sample_pt = lambda seq, ts, mk=None, gap=False: {
        'seq': seq, 'ts': ts, 't': datetime.fromtimestamp(ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M:%S'),
        'backfilled': False, 'gap_before': gap, 'marker': mk,
        'by_currency': {'USDT': {'opening_total': '1000', 'total_assets': '1000', 'total_assets_no_fund_est': '1000', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}},
        'fx': {'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.00'}, 'as_of_date': '2026-12-17'},
    }
    mk_obj = {'kind': 'nav_settlement', 'label': '净值校正', 'detail': 'kept', 'ts': ts2, 't': '10:00'}
    base_doc = {
        'schema': 1, 'date': '2026-12-17', 'latest_seq': 3, 'curve_version': 1,
        'per_currency': {'USDT': {'opening_total': '1000', 'closing_total': '1000', 'closing_total_no_fund_est': '1000', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0', 'tier_values': {'market_quote': '1000'}}},
        'fund_details': [], 'active_markets': ['CRYPTO'], 'stale_warnings': [], 'markers': [mk_obj],
        'fx_open': {'fx_as_of_date': '2026-12-16', 'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.00'}},
        'fx_close': {'fx_as_of_date': '2026-12-17', 'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.00'}},
        'points': [sample_pt(1, ts0), sample_pt(2, ts1, gap=True), sample_pt(3, ts2, mk=mk_obj)],
        'updated_at': t0.isoformat(),
    }
    live_assets = [{'kind': 'crypto', 'asset_key': 'btc', 'currency': 'USDT', 'okx_inst': 'BTC-USDT', 'base_price': '1000', 'end_qty': '1', 'base_quote_at': t0.isoformat()}]
    assert live_eng.register_owner_baseline('legacy', '2026-12-17', base_doc, live_assets=live_assets, okx_insts={'BTC-USDT'}, yahoo_syms=set(), yahoo_markets={})

    # Same-second memory tick at exact ts2 -> coalesces at ts2 (NO future ts2+1) while preserving persisted marker & unmutated stored_doc!
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1001'), t0, source='WS')
    d_same = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t0.astimezone(timezone.utc), force=True)
    assert d_same is not None
    assert len(d_same['points']) == 3
    assert d_same['points'][2]['marker'] == mk_obj
    assert int(d_same['points'][2]['ts']) == ts2
    assert int(live_eng._OWNER_BASELINES['legacy'].stored_doc['points'][2]['seq']) == 3

    # Cross-second tick at t0+1s preserves persisted 3-point prefix intact before appending memory tail
    t_cross = t0 + timedelta(seconds=1)
    monkeypatch.setattr(pnl_calendar, 'now', lambda dt=t_cross: dt.astimezone(timezone.utc))
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1002'), t_cross, source='WS')
    d_cross = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t_cross.astimezone(timezone.utc), force=True)
    assert d_cross is not None
    assert len(d_cross['points']) == 4
    assert d_cross['points'][2]['marker'] == mk_obj
    assert int(d_cross['points'][3]['ts']) == ts2 + 1

    # Push 64 more ticks (3s apart) -> total 65 ordinary memory points -> trimmed cleanly FIFO to newest 60 (seqs 10..69)
    last_doc = d_cross
    for i in range(1, 65):
        t_i = t0 + timedelta(seconds=3 * i + 2)
        monkeypatch.setattr(pnl_calendar, 'now', lambda dt=t_i: dt.astimezone(timezone.utc))
        live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal(str(1002 + i)), t_i, source='WS')
        last_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t_i.astimezone(timezone.utc), force=True)
        assert last_doc is not None

    pts = last_doc['points']
    # 3 persisted baseline points + 60 newest ordinary memory points = 63 total
    assert len(pts) == 3 + live_eng._MAX_MEMORY_TAIL_POINTS
    assert [int(p['seq']) for p in pts[:2]] == [1, 2]
    assert pts[1]['gap_before'] is True
    assert pts[2]['marker'] == mk_obj
    # Ordinary memory tail contains strictly the NEWEST 60 points (seqs 10..69; oldest 5..9 evicted FIFO)
    mem_seqs = [int(p['seq']) for p in pts[3:]]
    assert mem_seqs == list(range(10, 70))
    assert all(int(pts[i]['ts']) < int(pts[i + 1]['ts']) for i in range(len(pts) - 1))
    # Canonical persisted baseline stored_doc remains completely unmutated!
    assert len(live_eng._OWNER_BASELINES['legacy'].stored_doc['points']) == 3
    assert [int(p['seq']) for p in live_eng._OWNER_BASELINES['legacy'].stored_doc['points']] == [1, 2, 3]


def test_p0c_old_clock_thread_never_evicts_newer_day_baseline(client, monkeypatch):
    """A stalled thread holding an older day's now_utc must never evict a newer day's registered baseline."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t_new = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t_new.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)
    _mock_btc_quotes(monkeypatch, {'p': Decimal('1050')})

    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    assert 'legacy' in live_eng._OWNER_BASELINES
    assert live_eng._OWNER_BASELINES['legacy'].day_str == '2026-12-17'

    t_old = datetime(2026, 12, 16, 23, 59, 50, tzinfo=BJ_TZ)
    assert live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t_old.astimezone(timezone.utc), force=True) is None
    assert 'legacy' in live_eng._OWNER_BASELINES
    assert live_eng._OWNER_BASELINES['legacy'].day_str == '2026-12-17'


def test_p0c_caught_exception_inside_outer_tx_rolls_back_atomically(client, monkeypatch):
    """Even if a caller catches per-asset failure inside an open transaction, savepoint rollback ensures
    NEITHER main doc NOR sub_doc survives in DB, and nothing is staged for post-commit publish."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t0.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)
    _mock_btc_quotes(monkeypatch, {'p': Decimal('1050')})

    sse_events: list = []
    monkeypatch.setattr(portfolio_live, '_notify_subscribers', lambda owner, ev: sse_events.append((owner, ev)))
    monkeypatch.setattr(subp, 'persist_per_asset_live_day', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('sub boom')))

    with Session.begin() as s:
        s.add(Setting(key='outer_sentinel', value='kept'))
        with pytest.raises(RuntimeError, match='sub boom'):
            portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    with Session() as s:
        assert s.get(Setting, 'outer_sentinel') is not None
        assert s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17')) is None
        assert s.get(Setting, subp.sub_assets_setting_key('legacy', '2026-12-17')) is None
    assert live_eng.get_memory_live_doc('legacy', '2026-12-17') is None
    assert sse_events == []


def test_p0c_no_change_db_commit_keeps_seq_and_mid_commit_holdings_change_activates(client, monkeypatch):
    """1) No-change DB refresh never regresses latest_seq below concurrent memory seq.
    2) If memory seq advances during DB commit while holdings changed, new holdings activate AND seq stays monotonic."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    clock = [t0.astimezone(timezone.utc)]
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: clock[0])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17))
    _seed_btc_holding(client)
    px = {'p': Decimal('1010')}
    _mock_btc_quotes(monkeypatch, px)

    with Session.begin() as s:
        d0 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    seq_db0 = int(d0['latest_seq'])

    # Advance memory seq twice ahead of DB
    for i in (1, 2):
        ti = t0 + timedelta(seconds=i * 2)
        clock[0] = ti.astimezone(timezone.utc)
        live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal(str(1010 + i)), ti, source='WS')
        live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    mem_seq_before = live_eng.get_memory_seq('legacy', '2026-12-17', 1)
    assert mem_seq_before > seq_db0

    # No-change DB sample at exact same minute/price -> latest_seq stays strictly monotonic above mem_seq_before
    clock[0] = t0.astimezone(timezone.utc)
    px['p'] = Decimal('1010')
    with Session.begin() as s:
        d_nc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=False)
    assert int(d_nc['latest_seq']) > mem_seq_before
    assert live_eng.get_memory_seq('legacy', '2026-12-17', 1) >= int(d_nc['latest_seq'])

    # Now mutate FX/markers/holdings mid-commit while memory seq advances ahead -> new baseline wins & seq bumps
    t1 = t0 + timedelta(seconds=10)
    clock[0] = t1.astimezone(timezone.utc)
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('BTC-USDT', Decimal('1025'), t1, source='WS')
    live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=clock[0], force=True)
    mid_seq = live_eng.get_memory_seq('legacy', '2026-12-17', 1)

    new_doc = dict(d_nc)
    new_doc['latest_seq'] = int(d_nc['latest_seq'])  # captured at base_seq before mid_seq memory ticks!
    new_doc['points'] = list(d_nc['points'])
    new_doc['fx_close'] = {'fx_as_of_date': '2026-12-17', 'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.35'}}
    new_doc['markers'] = [{'kind': 'fx_reconcile', 'ts': int(t1.timestamp()), 't': '10:00'}]
    new_assets = [{'kind': 'crypto', 'currency': 'USDT', 'okx_inst': 'ETH-USDT', 'base_price': '2000', 'end_qty': '1'}]
    published_out: dict[str, int] = {}
    ok = live_eng.register_owner_baseline(
        owner='legacy',
        day_str='2026-12-17',
        stored_doc=new_doc,
        live_assets=new_assets,
        okx_insts={'ETH-USDT'},
        yahoo_syms=set(),
        yahoo_markets={},
        sample_started_at_utc=clock[0] + timedelta(seconds=1),
        published_seq_out=published_out,
    )
    assert ok is True
    assert published_out.get('seq', 0) > mid_seq
    mem_after = live_eng.get_memory_live_doc('legacy', '2026-12-17')
    assert mem_after is not None
    assert int(mem_after['latest_seq']) == published_out['seq']
    assert mem_after.get('fx_close') == new_doc['fx_close']
    assert mem_after.get('markers') == new_doc['markers']
    assert live_eng._OWNER_BASELINES['legacy'].live_assets == new_assets


def test_p0c_full_rebuild_same_second_no_future_ts_and_db_2000_cap_preserves_markers_and_gaps(client, monkeypatch):
    """1) Full rebuild when last reconstructed bar is at exact cur_ts merges in-place (ZERO cur_ts+1 future ts,
    even with both NAV & FX diffs).
    2) DB 2000-point cap drops oldest ordinary points first and preserves earliest markers & gap_before points."""
    live_eng.clear_live_engine_state()
    portfolio_live._clear_shared_quote_cache()
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t0.astimezone(timezone.utc))
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.20')
    _seed_btc_holding(client)
    _mock_btc_quotes(monkeypatch, {'p': Decimal('1050')})

    orig_recon = portfolio_live._reconstruct_intraday_points
    ts_exact = int(t0.timestamp())

    def recon_with_same_sec_diff(*args, **kwargs):
        pts = orig_recon(*args, **kwargs)
        pt = dict(pts[-1])
        pt.update(ts=ts_exact, t='10:00')
        pt['by_currency'] = {'USDT': {'opening_total': '999'}}
        pt['fx'] = {'rates': {'USDT': '1', 'CNY': '7.00'}}
        if int(pts[-1]['ts']) == ts_exact:
            pts[-1] = pt
        else:
            pt['seq'] = len(pts) + 1
            pts.append(pt)
        return pts

    monkeypatch.setattr(portfolio_live, '_reconstruct_intraday_points', recon_with_same_sec_diff)
    with Session.begin() as s:
        rebuilt_doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)
    pts_rb = rebuilt_doc['points']
    assert max(int(p['ts']) for p in pts_rb) <= ts_exact
    assert int(pts_rb[-1]['ts']) == ts_exact
    assert pts_rb[-1].get('marker') is not None
    assert all(int(pts_rb[i]['ts']) < int(pts_rb[i + 1]['ts']) for i in range(len(pts_rb) - 1))

    # Now test DB 2000-point trim with an early marker (idx=1) and early active-market gap (idx=2)
    monkeypatch.setattr(portfolio_live, '_reconstruct_intraday_points', orig_recon)
    day_start = datetime(2026, 12, 17, 0, 0, 0, tzinfo=BJ_TZ)
    t_end = datetime(2026, 12, 17, 11, 0, 0, tzinfo=BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t_end.astimezone(timezone.utc))

    early_mk = {'kind': 'nav_settlement', 'ts': int((day_start + timedelta(minutes=1)).timestamp()), 't': '00:01'}
    seed_pts: list[dict] = [
        {'ts': int(day_start.timestamp()), 't': '00:00', 'seq': 1, 'val': '1000', 'pnl': '0', 'backfilled': False, 'by_currency': {}},
        {'ts': int((day_start + timedelta(minutes=1)).timestamp()), 't': '00:01', 'seq': 2, 'val': '1001', 'pnl': '1', 'backfilled': False, 'marker': early_mk, 'by_currency': {}},
        # 20-minute CRYPTO active gap (00:01 -> 00:21) triggers gap_before=True on idx=2!
        {'ts': int((day_start + timedelta(minutes=21)).timestamp()), 't': '00:21', 'seq': 3, 'val': '1002', 'pnl': '2', 'backfilled': False, 'by_currency': {}},
    ]
    base_ts = int((day_start + timedelta(minutes=21)).timestamp())
    for k in range(1, 2048):
        tk = base_ts + k * 5
        seed_pts.append({
            'ts': tk, 't': '01:00', 'seq': 3 + k, 'val': '1002', 'pnl': '2',
            'backfilled': False, 'by_currency': {},
        })
    seed_doc = dict(rebuilt_doc)
    seed_doc['points'] = seed_pts
    seed_doc['latest_seq'] = 2050
    seed_doc['active_markets'] = ['CRYPTO']
    with Session.begin() as s:
        row = s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17'))
        row.value = seed_doc

    t_after = datetime.fromtimestamp(seed_pts[-1]['ts'] + 5, timezone.utc).astimezone(BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t_after.astimezone(timezone.utc))
    with Session.begin() as s:
        trimmed_doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    pts_t = trimmed_doc['points']
    assert len(pts_t) == 2000
    assert int(pts_t[0]['ts']) == int(day_start.timestamp())
    assert any(p.get('marker') == early_mk for p in pts_t)
    assert any(p.get('gap_before') is True and int(p['ts']) == base_ts for p in pts_t)
    assert all(int(pts_t[i]['ts']) < int(pts_t[i + 1]['ts']) for i in range(len(pts_t) - 1))

    # When > 2000 protected (marker/gap) points exist, DB soft cap MUST allow > 2000 without dropping any protected point!
    protected_pts: list[dict] = [
        {'ts': int(day_start.timestamp()), 't': '00:00', 'seq': 1, 'val': '1000', 'pnl': '0', 'backfilled': False, 'by_currency': {}},
    ]
    for k in range(1, 2006):
        tk = base_ts + k * 5
        protected_pts.append({
            'ts': tk, 't': '01:00', 'seq': 1 + k, 'val': '1002', 'pnl': '2',
            'backfilled': False, 'by_currency': {},
            'marker': {'kind': 'nav_settlement', 'ts': tk, 't': '01:00'},
        })
    prot_doc = dict(trimmed_doc)
    prot_doc['points'] = protected_pts
    prot_doc['latest_seq'] = 2006
    with Session.begin() as s:
        row = s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17'))
        row.value = prot_doc

    t_prot_after = datetime.fromtimestamp(protected_pts[-1]['ts'] + 5, timezone.utc).astimezone(BJ_TZ)
    for mod in (pnl_calendar, fx_mod, position_events):
        monkeypatch.setattr(mod, 'now', lambda: t_prot_after.astimezone(timezone.utc))
    with Session.begin() as s:
        kept_doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=date(2026, 12, 17), force_live=True)

    pts_kept = kept_doc['points']
    assert len(pts_kept) == len(protected_pts) + 1
    assert sum(1 for p in pts_kept if p.get('marker') is not None) == 2005
