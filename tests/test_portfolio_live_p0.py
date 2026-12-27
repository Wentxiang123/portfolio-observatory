"""Isolated regression tests covering all 6 P0 items from 组合实时收益图方案_v1.md."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import threading
import time
from uuid import uuid4

import pytest

from test_api import client as _base_client, isolated_uploads
from app import fx as fx_mod, live_quote_engine, pnl_calendar, portfolio_live, position_events
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ

_BG_THREAD_PREFIXES = ('live-sample-', 'live-integrity-', 'live-wake-retry-', 'feeder-review-', 'live-yf', 'live-ot')


def _clear_all_live_caches() -> None:
    """Clear ALL in-memory live/calendar/quote caches so tests never leak stale quotes across runs."""
    with portfolio_live._QUOTE_CACHE_LOCK:
        portfolio_live._QUOTE_CACHE.clear()
        portfolio_live._LAST_TRUSTED_QUOTES.clear()
    with portfolio_live._WAKE_LOCK:
        portfolio_live._WAKE_RETRY_STEP.clear()
        portfolio_live._LAST_QUOTE_OUTAGE.clear()
    with portfolio_live._INTEGRITY_LOCK:
        portfolio_live._LAST_INTEGRITY_DAY.clear()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._PINGZHONG_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()
    live_quote_engine.LIVE_QUOTE_HUB.clear()


def _drain_live_background_threads(timeout_s: float = 20.0) -> None:
    """Wait for all background live/integrity/feeder threads to exit before schema drop_all."""
    live_quote_engine.stop_live_engine(timeout=5.0)
    deadline = time.monotonic() + timeout_s
    while True:
        alive = [
            t for t in threading.enumerate()
            if t is not threading.current_thread()
            and t.is_alive()
            and t.name.startswith(_BG_THREAD_PREFIXES)
        ]
        if not alive:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f'Background live threads did not exit before schema teardown: {[t.name for t in alive]}'
            )
        for t in alive:
            t.join(timeout=min(remaining, 1.0))


@pytest.fixture(autouse=True)
def _isolate_live_state():
    _drain_live_background_threads()
    _clear_all_live_caches()
    try:
        yield
    finally:
        _clear_all_live_caches()


@pytest.fixture
def client(_base_client):
    try:
        yield _base_client
    finally:
        # Strictly drain background DB threads BEFORE `_base_client` calls `Base.metadata.drop_all(isolated)`!
        _drain_live_background_threads()


def _seed_fx(day_open: date, day_close: date, cny_open: str, cny_close: str, myr_open: str = '4.40', myr_close: str = '4.45'):
    open_ts = datetime(day_open.year, day_open.month, day_open.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    ts = datetime(day_close.year, day_close.month, day_close.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    with Session.begin() as s:
        fx_mod.save_historical_fx_day(s, day_open, {
            'date': day_open.isoformat(), 'fx_as_of_date': day_open.isoformat(), 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': cny_open, 'MYR': myr_open},
            'source': 'TestFX', 'as_of': open_ts.isoformat(), 'fetched_at': ts.isoformat(),
            'is_estimated': False, 'estimated_currencies': [],
        })
        fx_mod.save_historical_fx_day(s, day_close, {
            'date': day_close.isoformat(), 'fx_as_of_date': day_close.isoformat(), 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': cny_close, 'MYR': myr_close},
            'source': 'TestFX', 'as_of': ts.isoformat(), 'fetched_at': ts.isoformat(),
            'is_estimated': False, 'estimated_currencies': [],
        })


def test_p0_1_and_p0_2_target_etf_mapping_and_dec17_159307_ex_dividend_case(client, monkeypatch):
    """P0-1: 021550/021551 -> 159307.SZ with custom overrides preserved.
    P0-2: Dec 17 159307.SZ ex-div +0.0117 corrects return from -1.746% to ~-0.725%, zero cash added,
    and conflict/split/anomalous-jump guards pause proxy valuation.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    # 1. Verify default mapping 021550 & 021551 -> 159307.SZ
    proxies = client.get('/api/fund-proxies').json()['items']
    assert proxies['021550']['proxy_symbol'] == '159307.SZ'
    assert proxies['021551']['proxy_symbol'] == '159307.SZ'
    assert proxies['007028']['proxy_symbol'] == '510580.SS'
    assert proxies['007466']['proxy_symbol'] == '512890.SS'

    # Custom override & disable preserved, delete restores 159307.SZ
    assert client.put('/api/fund-proxies/021550', json={'proxy_symbol': '515100.SS', 'ratio': '0.90', 'enabled': False}).status_code == 200
    over = client.get('/api/fund-proxies').json()['items']['021550']
    assert over['source'] == 'user' and over['enabled'] is False
    assert client.delete('/api/fund-proxies/021550').status_code == 200
    assert client.get('/api/fund-proxies').json()['items']['021550']['proxy_symbol'] == '159307.SZ'

    # 2. Exact Dec 17 159307.SZ ex-dividend case (Section 4 of 组合实时收益图方案_v1.md)
    fixed_now = datetime(2026, 12, 17, 15, 5, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    # Seed manual holding for 021550: 500 shares @ prev_nav 1.10000 -> principal ~550.00 CNY, 0 cash
    r_add = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '021550',
            'value': '550.00', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '021550',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    })
    assert r_add.status_code == 200

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('1.10000'))],
    )
    # Yahoo returns unadjusted 1.088 (12-16) -> 1.068 (12-17) AND caches div=0.0117 on 12-17
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (
            fixed_now,
            {'dividends': {date(2026, 12, 17): {'amount': Decimal('0.0117'), 'source': 'yahoo'}}, 'splits': {}},
        )
        return (
            [
                (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.088')),
                (datetime(2026, 12, 17, 10, 0, tzinfo=BJ_TZ), Decimal('1.073')),
                (datetime(2026, 12, 17, 14, 55, tzinfo=BJ_TZ), Decimal('1.068')),
            ],
            Decimal('1.088'),
        )

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    live = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    fd = live['fund_details'][0]
    assert fd['fund_code'] == '021550'
    assert fd['proxy_symbol'] == '159307.SZ'
    assert fd['ex_div_amount'] == '0.0117'
    # proxy_ret = (1.068 + 0.0117)/1.088 - 1 = -0.00762867 -> ret_pct = -0.76%
    # 0.95 * proxy_ret = -0.7247% (vs unadjusted -1.746%!)
    assert Decimal(fd['proxy_return_pct']) == Decimal('-0.76')
    assert abs(Decimal(fd['pnl']) - Decimal('-3.99')) < Decimal('0.10')
    # Target ETF dividend NEVER creates personal cash!
    assert Decimal(live['coverage']['cash_pct']) == Decimal('0')
    assert Decimal(live['net_flow']) == Decimal('0')

    # 3. Conflict guard: if Yahoo reports a conflicting dividend vs local verified 0.0117, pause proxy!
    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (
        fixed_now,
        {'dividends': {date(2026, 12, 17): {'amount': Decimal('0.0500'), 'source': 'yahoo'}}, 'splits': {}},
    )
    pv_conflict = pnl_calendar.compute_fund_cn_proxy_valuation(
        proxy_sym='159307.SZ', ratio=Decimal('0.95'),
        prev_nav_date=date(2026, 12, 16), prev_nav=Decimal('1.0686'),
        start_qty=Decimal('500'), target_day=date(2026, 12, 17),
        p_bars=[(datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.088')),
                (datetime(2026, 12, 17, 14, 55, tzinfo=BJ_TZ), Decimal('1.068'))],
        p_prev_close=Decimal('1.088'), allow_event_fetch=False,
    )
    assert pv_conflict['paused'] is True and '冲突' in pv_conflict['reason']

    # 4. Anomalous jump (>12%) without dividend pauses proxy!
    pnl_calendar._YAHOO_EVENTS_CACHE['510580.SS'] = (fixed_now, {'dividends': {}, 'splits': {}})
    pv_jump = pnl_calendar.compute_fund_cn_proxy_valuation(
        proxy_sym='510580.SS', ratio=Decimal('0.95'),
        prev_nav_date=date(2026, 12, 16), prev_nav=Decimal('1.5000'),
        start_qty=Decimal('100'), target_day=date(2026, 12, 17),
        p_bars=[(datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('3.00')),
                (datetime(2026, 12, 17, 14, 55, tzinfo=BJ_TZ), Decimal('2.40'))],
        p_prev_close=Decimal('3.00'), allow_event_fetch=False,
    )
    assert pv_jump['paused'] is True and '异常跳变' in pv_jump['reason']


def test_p0_3_p0_4_p0_5_full_portfolio_pure_bond_cash_fx_and_flow_exclusion(client, monkeypatch):
    """P0-3: Pure bond 007169 keeps principal in total assets & reflects FX in USD.
    P0-4 & P0-5: Multi-currency portfolio with cash, external deposit & internal trade excluded from net_pnl,
    00:00 starts at 0, currency switch preserves exact asset set and non-overlapping breakdown.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 12, 15, tzinfo=BJ_TZ).astimezone(timezone.utc)  # During A-share lunch!
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    # USD/CNY moves 7.00 -> 7.10 (+1.43% USD strength)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.10', '4.40', '4.45')

    # Holdings: 007466 feeder (500 sh), 007169 pure bond (1000 sh), AMZN US stock (2 sh) + cash (CNY 500, USD 100)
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
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '400', 'quantity': '2', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200
    assert client.put('/api/portfolio/cash', json={'currency': 'CNY', 'amount': '500', 'expected': None}).status_code == 200
    assert client.put('/api/portfolio/cash', json={'currency': 'USD', 'amount': '100', 'expected': None}).status_code == 200

    # Record BOTH an external buy (+1 AMZN @ 200 USD external) AND an internal buy_cash (+0.5 AMZN @ 200 USD from cash)
    assert client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AMZN', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AMZN',
        'action_type': 'buy_external', 'occurred_at': '2026-12-17T01:00:00+08:00',
        'quantity': '1', 'price': '200', 'amount': '200', 'fee': '0',
    }).status_code == 200
    assert client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AMZN', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AMZN',
        'action_type': 'buy_cash', 'occurred_at': '2026-12-17T02:00:00+08:00',
        'quantity': '0.5', 'price': '200', 'amount': '100', 'fee': '0',
    }).status_code == 200

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('2.00'))] if code == '007466' else [(date(2026, 12, 16), Decimal('1.00'))],
    )
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
        if sym == '512890.SS':
            return (
                [
                    (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                    (datetime(2026, 12, 17, 11, 25, tzinfo=BJ_TZ), Decimal('1.02')),  # +2% -> est +19 CNY
                ],
                Decimal('1.00'),
            )
        # AMZN flat at 200 (0 price PnL -> isolates flow & FX verification!)
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('200')),
            ],
            Decimal('200'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    cny = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    usd = client.get('/api/portfolio/live-pnl?display_currency=USD').json()
    myr = client.get('/api/portfolio/live-pnl?display_currency=MYR').json()

    # 1. At 00:00 open point, net_pnl == 0 strictly!
    assert Decimal(cny['points'][0]['net_pnl']) == Decimal('0')
    assert Decimal(usd['points'][0]['net_pnl']) == Decimal('0')

    # 2. Pure bond 007169 principal (1000 CNY) is included in total_assets & carry_nav_pct > 0, never dropped!
    bond_fd = next(f for f in cny['fund_details'] if f['fund_code'] == '007169')
    assert bond_fd['valuation_tier'] == 'carry_nav'
    assert Decimal(bond_fd['market_value']) == Decimal('1000')
    assert Decimal(bond_fd['pnl']) == Decimal('0')
    assert Decimal(cny['coverage']['carry_nav_pct']) > Decimal('0')

    # 3. External flow (+200 USD at 01:00, FIXED at 01:00 available FX 7.00 = +1400 CNY, flow_fx_estimated=True)
    #    and internal trade (100 USD cash->AMZN) produce ZERO fake profit!
    # Opening in CNY: CNY (1000+1000+500=2500) + USD (400+100=500 * 7.00 = 3500) = 6000 CNY
    # Closing in CNY: CNY (1019+1000+500=2519) + USD (3.5*200=700 + 0 cash = 700 * 7.10 = 4970) = 7489 CNY
    # Net flow fixed at occurrence-time FX (01:00 < 12:00): +200 * 7.00 = +1400 CNY
    # Expected net_pnl = 7489 - 6000 - 1400 = +89 CNY (= +19 CNY feeder + 50 CNY opening FX + 20 CNY post-inflow FX!)
    assert abs(Decimal(cny['opening_total']) - Decimal('6000')) < Decimal('0.01')
    assert abs(Decimal(cny['total_assets']) - Decimal('7489')) < Decimal('0.01')
    assert abs(Decimal(cny['net_flow']) - Decimal('1400')) < Decimal('0.01')
    assert abs(Decimal(cny['net_pnl']) - Decimal('89')) < Decimal('0.01')
    assert cny['data_quality']['flow_fx_estimated'] is True
    # Dashed baseline ("基金维持昨值") removes +19 CNY feeder estimate -> +70 CNY (pure FX)!
    assert abs(Decimal(cny['net_pnl_no_fund_est']) - Decimal('70')) < Decimal('0.01')

    # 4. Non-overlapping breakdown sums EXACTLY to net_pnl across ALL display currencies (CNY, USD, MYR)
    for view in (cny, usd, myr):
        bd = view['breakdown']
        bd_sum = Decimal(bd['cn_fund']) + Decimal(bd['equity']) + Decimal(bd['crypto']) + Decimal(bd['fx'])
        assert abs(bd_sum - Decimal(view['net_pnl'])) < Decimal('0.001')
        assert len(view['fund_details']) == 2  # Asset set stays identical across currencies!

    # 5. During A-share lunch (12:15), feeder estimate stays +19 CNY (does NOT jump to zero!)
    assert abs(Decimal(cny['breakdown']['cn_fund']) - Decimal('19')) < Decimal('0.01')


def test_p0_6_evening_nav_settlement_cross_day_idempotency_and_sse_reconnect(client, monkeypatch):
    """P0-6: Evening official NAV applies only delta with 净值校正 marker, syncs pnl_calendar,
    is strictly idempotent on repeated fetches, late next-day NAV shifts next day's opening baseline
    without booking yesterday's gain as today's PnL, and SSE reconnects cleanly with after_seq.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    day17_afternoon = datetime(2026, 12, 17, 15, 5, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_afternoon)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_afternoon)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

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
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (pnl_calendar.now(), {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2026, 12, 17, 14, 55, tzinfo=BJ_TZ), Decimal('1.02')),  # +2% -> est +19 CNY
            ],
            Decimal('1.00'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # 1. Afternoon sample: 007466 estimated +19, 007169 awaiting NAV (0)
    r_pm = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert Decimal(r_pm['net_pnl']) == Decimal('19')
    seq_before_settle = r_pm['seq']

    # 2. Evening 20:30: 007466 official NAV publishes 2.04 (+20 CNY, delta = +1 over +19 estimate!)
    day17_evening = datetime(2026, 12, 17, 20, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_evening)
    navs['007466'].append((date(2026, 12, 17), Decimal('2.04')))

    r_eve = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert Decimal(r_eve['net_pnl']) == Decimal('20')
    assert len(r_eve['markers']) == 1
    assert r_eve['markers'][0]['label'] == '净值校正'
    # Verify both 'estimate' (+19) and 'settled' (+20) modes are preserved!
    assert 'estimate' in r_eve['available_modes'] and 'settled' in r_eve['available_modes']
    r_est_view = client.get('/api/portfolio/live-pnl?date=2026-12-17&display_currency=CNY&mode=estimate').json()
    assert Decimal(r_est_view['net_pnl']) == Decimal('19')
    # Shared PnL calendar synced automatically!
    cal_17 = client.get('/api/calendar/day?date=2026-12-17&currency=CNY').json()
    a_7466 = next(a for a in cal_17['assets'] if a['symbol'] == '007466')
    assert Decimal(a_7466['pnl']) == Decimal('20')

    # 3. Repeated fetch is strictly idempotent (no duplicate 净值校正 marker, no double-counting)
    r_idem = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert Decimal(r_idem['net_pnl']) == Decimal('20')
    assert len(r_idem['markers']) == 1

    # 4. SSE stream reconnect with after_seq returns ONLY missed points (seq > seq_before_settle)
    with client.stream('GET', f'/api/portfolio/live-pnl/stream?display_currency=CNY&after_seq={seq_before_settle}') as resp:
        assert resp.status_code == 200
        events = []
        cur_ev = None
        for line in resp.iter_lines():
            if line.startswith('event:'):
                cur_ev = line.split(':', 1)[1].strip()
            elif line.startswith('data:'):
                events.append((cur_ev, json.loads(line.split(':', 1)[1].strip())))
                if cur_ev == 'snapshot':
                    break
        snap_ev = next(d for ev, d in events if ev == 'snapshot')
        assert all(p['seq'] > seq_before_settle for p in snap_ev['points'])
        assert len(snap_ev['points']) >= 1

    # 5. Cross-day late NAV: on Dec 18 morning, sample Dec 18 first (before 007169's Dec 17 NAV arrives),
    # then 007169's Dec 17 official NAV (1.005 -> +5 CNY) arrives late!
    day18_morning = datetime(2026, 12, 18, 9, 15, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day18_morning)
    monkeypatch.setattr(fx_mod, 'now', lambda: day18_morning)
    _seed_fx(date(2026, 12, 17), date(2026, 12, 18), '7.00', '7.00')
    r_18_before = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert Decimal(r_18_before['opening_total']) == Decimal('2020')  # 007466 (1020) + 007169 (1000)
    assert Decimal(r_18_before['net_pnl']) == Decimal('0')

    # Now 007169 publishes Dec 17 NAV = 1.005 (+5 CNY belonging to Dec 17!)
    navs['007169'].append((date(2026, 12, 17), Decimal('1.005')))
    portfolio_live.run_live_sampler_tick(owner='legacy', allow_network=True)

    # Dec 17 now settled at +25 CNY (+20 from 007466 + 5 from 007169)
    r_17_final = client.get('/api/portfolio/live-pnl?date=2026-12-17&display_currency=CNY&mode=settled').json()
    assert Decimal(r_17_final['net_pnl']) == Decimal('25')
    # Dec 18's opening baseline shifted cleanly to 2025, and Dec 18 net_pnl stays 0 (yesterday's +5 NOT booked into today!)
    r_18_after = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
    assert Decimal(r_18_after['opening_total']) == Decimal('2025')
    assert Decimal(r_18_after['net_pnl']) == Decimal('0')


def test_review_missing_intermediate_trading_day_freezes_and_weekend_passes(monkeypatch):
    """Review fix 1: prev_nav_date=12-16, target=12-18 with only 12-16 & 12-18 bars MUST freeze (missing 12-17 trading day + ex-div),
    while genuine weekends (Fri 12-18 -> Mon 12-21) pass without false pause.
    """
    fixed_now = datetime(2026, 12, 18, 15, 5, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (
        fixed_now,
        {'dividends': {date(2026, 12, 17): {'amount': Decimal('0.0117'), 'source': 'yahoo'}}, 'splits': {}},
    )

    # 1. Missing intermediate trading day 2026-12-17 -> MUST freeze/pause, NOT return ok=True / 0.9843!
    res_gap = pnl_calendar.compute_fund_cn_proxy_valuation(
        proxy_sym='159307.SZ',
        ratio=Decimal('0.95'),
        prev_nav_date=date(2026, 12, 16),
        prev_nav=Decimal('1.0000'),
        start_qty=Decimal('100'),
        target_day=date(2026, 12, 18),
        p_bars=[
            (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.088')),
            (datetime(2026, 12, 18, 14, 55, tzinfo=BJ_TZ), Decimal('1.070')),
        ],
        p_prev_close=Decimal('1.088'),
        allow_event_fetch=False,
    )
    assert res_gap['ok'] is False
    assert res_gap['paused'] is True
    assert '2026-12-17' in res_gap['reason']

    # 2. When 2026-12-17 IS present -> chains 12-16 -> 12-17 (with +0.0117 ex-div!) -> 12-18 cleanly
    res_chained = pnl_calendar.compute_fund_cn_proxy_valuation(
        proxy_sym='159307.SZ',
        ratio=Decimal('0.95'),
        prev_nav_date=date(2026, 12, 16),
        prev_nav=Decimal('1.0000'),
        start_qty=Decimal('100'),
        target_day=date(2026, 12, 18),
        p_bars=[
            (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.088')),
            (datetime(2026, 12, 17, 14, 55, tzinfo=BJ_TZ), Decimal('1.068')),
            (datetime(2026, 12, 18, 14, 55, tzinfo=BJ_TZ), Decimal('1.070')),
        ],
        p_prev_close=Decimal('1.088'),
        allow_event_fetch=False,
    )
    assert res_chained['ok'] is True
    assert res_chained['chained_days'] == 1
    # Day1 ret = (1.068+0.0117)/1.088 - 1 = -0.00762867 -> nav1 = 1 * (1 - 0.007247) = 0.992753
    # Day2 ret = 1.070/1.068 - 1 = +0.00187266 -> nav2 = 0.992753 * (1 + 0.001779) = 0.9945 (NOT 0.9843!)
    assert abs(res_chained['est_nav'] - Decimal('0.9945')) <= Decimal('0.0002')

    # 3. Genuine weekend (Fri 2026-12-18 -> Mon 2026-12-21) has NO missing trading days -> passes cleanly!
    res_wknd = pnl_calendar.compute_fund_cn_proxy_valuation(
        proxy_sym='159307.SZ',
        ratio=Decimal('0.95'),
        prev_nav_date=date(2026, 12, 18),
        prev_nav=Decimal('1.0000'),
        start_qty=Decimal('100'),
        target_day=date(2026, 12, 21),
        p_bars=[
            (datetime(2026, 12, 18, 14, 55, tzinfo=BJ_TZ), Decimal('1.070')),
            (datetime(2026, 12, 21, 14, 55, tzinfo=BJ_TZ), Decimal('1.080')),
        ],
        p_prev_close=Decimal('1.070'),
        allow_event_fetch=False,
    )
    assert res_wknd['ok'] is True
    assert res_wknd['paused'] is False
    assert res_wknd['chained_days'] == 0


def test_review_per_point_fx_settled_fund_in_curve_and_live_calendar_parity(client, monkeypatch):
    """Review fix 2 & 4: Early morning points must NOT carry EOD r1/fx_c; settled official-NAV fund (+0.96 CNY)
    must stay in the portfolio curve so timeline[-1] == daily net_pnl (0 diff) and live chart == calendar!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 21, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)

    # Seed opening FX (7.00) and EOD daily FX fix (7.10 with midnight date-only as_of -> NOT available at 02:00!)
    with Session.begin() as s:
        fx_mod.save_historical_fx_day(s, date(2026, 12, 16), {
            'date': '2026-12-16', 'fx_as_of_date': '2026-12-16', 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.00'},
            'source': 'TestFX', 'as_of': '2026-12-16T00:00:00+00:00', 'fetched_at': '2026-12-16T16:00:00+00:00',
            'is_estimated': False, 'estimated_currencies': [],
        })
        fx_mod.save_historical_fx_day(s, date(2026, 12, 17), {
            'date': '2026-12-17', 'fx_as_of_date': '2026-12-17', 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.10'},
            'source': 'TestFX', 'as_of': '2026-12-17T00:00:00+00:00', 'fetched_at': '2026-12-17T00:00:00+00:00',
            'is_estimated': False, 'estimated_currencies': [],
        })

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007466',
                'value': '100', 'quantity': '96', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007466',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    # 007466 official NAV settled: 1.00 -> 1.01 => +0.96 CNY!
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('1.00')), (date(2026, 12, 17), Decimal('1.01'))],
    )
    # AMZN moves 200 -> 202 (+2 USD) at 02:00 & 04:00 BJ
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 2, 0, tzinfo=BJ_TZ), Decimal('201')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('202')),
            ],
            Decimal('200'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # Refresh calendar ONLY first (verify calendar fallback path without portfolio_live!)
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()

    # Expected daily net_pnl in CNY:
    # AMZN: +2 USD * 7.10 = +14.20 CNY; FX on 200 USD: 200 * (7.10 - 7.00) = +20.00 CNY; 007466: +0.96 CNY
    # Total = 35.16 CNY
    assert abs(Decimal(cal_day['net_pnl']) - Decimal('35.16')) < Decimal('0.001')
    # Early point 00:00 MUST be 0 (not +20 FX!); 02:00 MUST use r0=7.00 -> +1 USD * 7.00 = +7.00 CNY (not +27.10!)
    pt_00 = cal_day['timeline'][0]
    pt_02 = next(p for p in cal_day['timeline'] if p['t'] == '02:00')
    assert Decimal(pt_00['pnl']) == Decimal('0')
    assert abs(Decimal(pt_02['pnl']) - Decimal('7.00')) < Decimal('0.01')
    # Final point MUST include settled +0.96 CNY fund -> exact match with net_pnl (0.00 diff, NOT 0.96 diff!)
    assert abs(Decimal(cal_day['timeline'][-1]['pnl']) - Decimal(cal_day['net_pnl'])) < Decimal('0.001')

    # Now sample live chart too and verify EXACT parity between live chart & calendar!
    live_day = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()
    assert abs(Decimal(live_day['net_pnl']) - Decimal(cal_day['net_pnl'])) < Decimal('0.001')
    assert abs(Decimal(live_day['points'][-1]['net_pnl']) - Decimal(live_day['net_pnl'])) < Decimal('0.001')
    assert Decimal(live_day['points'][0]['net_pnl']) == Decimal('0')
    # Morning 02:00 point in live chart ALSO uses r0=7.00 (+7.00 CNY), never premature EOD FX!
    live_02 = next(p for p in live_day['points'] if p['t'] == '02:00')
    assert abs(Decimal(live_02['net_pnl']) - Decimal('7.00')) < Decimal('0.01')


def test_review_brk_b_timeout_hides_incomplete_totals_in_both_calendar_and_live(client, monkeypatch):
    """Review fix 3: When BRK-B times out today, BOTH live chart and calendar MUST hide incomplete
    full-portfolio totals (total_assets/closing_total/net_pnl = None) and explicitly report BRK-B as unvalued.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 15, 10, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
                'value': '450', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'BRK-B',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    def fake_yahoo(sym, range_str='10d'):
        if sym == 'BRK-B':
            raise TimeoutError('Yahoo request timed out for BRK-B')
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('205')),
            ],
            Decimal('200'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_day = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()

    # BOTH calendar and live chart MUST refuse to show incomplete totals when BRK-B timed out!
    assert cal_day['is_complete_portfolio'] is False
    assert cal_day['opening_total'] is None
    assert cal_day['closing_total'] is None
    assert cal_day['net_pnl'] is None
    assert cal_day['unvalued_count'] == 1
    assert cal_day['unvalued_items'][0]['symbol'] == 'BRK-B'
    assert abs(Decimal(cal_day['covered_net_pnl']) - Decimal('35')) < Decimal('0.01')  # AMZN +5 USD * 7 = +35 CNY

    assert live_day['is_complete_portfolio'] is False
    assert live_day['opening_total'] is None
    assert live_day['total_assets'] is None
    assert live_day['net_pnl'] is None
    assert live_day['coverage']['unvalued_count'] == 1
    assert live_day['coverage']['unvalued_items'][0]['symbol'] == 'BRK-B'
    assert abs(Decimal(live_day['covered_net_pnl']) - Decimal('35')) < Decimal('0.01')


def test_perf_nonblocking_get_sse_bounded_timeout_and_stale_fallback(client, monkeypatch):
    """Performance & resilience:
    1. Cold GET /api/portfolio/live-pnl & SSE return immediately with status='preparing' (never block on network).
    2. Parallel batch fetch respects strict wall-clock timeout even when a socket hangs.
    3. Subsequent timeout on previously-quoted asset preserves last trusted quote with stale_warnings,
       while cold-start hung asset stays unvalued (never silently zeroed).
    """
    import time

    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 14, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(portfolio_live, 'BATCH_FETCH_TIMEOUT_SEC', 1.0)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
                'value': '450', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'BRK-B',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    # Block background trigger during cold GET/SSE check so we deterministically verify immediate 'preparing'
    bg_called = {'n': 0}
    monkeypatch.setattr(portfolio_live, 'trigger_background_sample', lambda owner, **kw: bg_called.__setitem__('n', bg_called['n'] + 1) or True)

    t0 = time.monotonic()
    r_cold = client.get('/api/portfolio/live-pnl?display_currency=CNY')
    assert r_cold.status_code == 200
    assert (time.monotonic() - t0) < 0.8
    assert r_cold.json()['status'] == 'preparing'
    assert bg_called['n'] == 1

    # SSE first frame ALSO returns immediately with status='preparing' (never blocks event loop!)
    t1 = time.monotonic()
    with client.stream('GET', '/api/portfolio/live-pnl/stream?display_currency=CNY') as resp:
        assert resp.status_code == 200
        first_data = None
        for line in resp.iter_lines():
            if line.startswith('data:'):
                first_data = json.loads(line.split(':', 1)[1].strip())
                break
        assert first_data is not None
        assert first_data['status'] == 'preparing'
        assert (time.monotonic() - t1) < 1.0

    # Bounded parallel timeout: AMZN succeeds in 0.05s, BRK-B hangs 5s -> batch returns in ~1.0s (NOT 5s!)
    hang_mode = {'brk': True, 'amzn': False}

    def fake_yahoo(sym, range_str='10d'):
        if sym == 'BRK-B' and hang_mode['brk']:
            time.sleep(4.0)
        if sym == 'AMZN' and hang_mode['amzn']:
            time.sleep(4.0)
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
        px = Decimal('205') if sym == 'AMZN' else Decimal('455')
        ref = Decimal('200') if sym == 'AMZN' else Decimal('450')
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), ref),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), px),
            ],
            ref,
        )

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    t2 = time.monotonic()
    r_ref1 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    elapsed = time.monotonic() - t2
    assert elapsed < 2.5  # Bounded timeout cut off the 4s BRK-B hang!
    # Cold-start hung BRK-B is unvalued (NOT silently zeroed out!), total_assets is None!
    assert r_ref1['is_complete_portfolio'] is False
    assert r_ref1['total_assets'] is None
    assert r_ref1['coverage']['unvalued_count'] == 1
    assert r_ref1['coverage']['unvalued_items'][0]['symbol'] == 'BRK-B'

    # Now both succeed (establishes trusted quotes for BOTH AMZN and BRK-B)
    hang_mode['brk'] = False
    r_ok = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r_ok['is_complete_portfolio'] is True
    assert abs(Decimal(r_ok['net_pnl']) - Decimal('70')) < Decimal('0.01')  # (+5 + +5) * 7 = 70 CNY

    # Now AMZN hangs on next refresh -> preserves AMZN's last trusted quote + emits stale warning!
    hang_mode['amzn'] = True
    r_stale = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r_stale['is_complete_portfolio'] is True
    assert abs(Decimal(r_stale['net_pnl']) - Decimal('70')) < Decimal('0.01')
    assert any('AMZN' in w and '可信报价' in w for w in r_stale['data_quality']['stale_warnings'])


def test_perf_settlement_no_duplicate_fetch_live_okx_spot_and_midnight_seq_reset(client, monkeypatch):
    """Verify:
    1. Official NAV settlement reuses already-fetched quote caches (no duplicate network calls).
    2. OKX spot ticker updates live PnL continuously between 5m candles.
    3. Cross-midnight rollover resets seq cleanly and SSE client_date mismatch does not starve Day 2.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    day17_t1 = datetime(2026, 12, 17, 15, 5, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_t1)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_t1)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USDT', 'symbol': 'SOL',
                'value': '100', 'quantity': '2', 'asset_type': 'crypto',
                'market': 'CRYPTO', 'market_symbol': 'SOL-USDT',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007466',
                'value': '1000', 'quantity': '500', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007466',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    call_counts = {'fund': 0, 'okx_candles': 0, 'okx_spot': 0, 'yahoo': 0}
    navs = [(date(2026, 12, 16), Decimal('2.00')), (date(2026, 12, 17), Decimal('2.04'))]
    spot_state = {'px': Decimal('52')}

    def fake_fund(code):
        call_counts['fund'] += 1
        return list(navs)

    def fake_okx_candles(inst_id, target_day):
        call_counts['okx_candles'] += 1
        return [
            (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('50')),
            (datetime(2026, 12, 17, 15, 0, tzinfo=BJ_TZ), Decimal('51')),
        ]

    def fake_okx_spot(inst_id):
        call_counts['okx_spot'] += 1
        return (pnl_calendar.bj_now(), spot_state['px'])

    def fake_yahoo(sym, range_str='10d'):
        call_counts['yahoo'] += 1
        return ([], Decimal('1.0'))

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', fake_fund)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', fake_okx_candles)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', fake_okx_spot)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # 1. Refresh settles 007466 official NAV AND syncs pnl_calendar — fund & okx candles MUST each be fetched ONLY ONCE!
    r1 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert call_counts['fund'] == 1
    assert call_counts['okx_candles'] == 1
    # SOL uses live spot 52 (+2*2 = +4 USD = +28 CNY) + 007466 (+20 CNY) = +48 CNY (NOT stuck at 5m candle 51!)
    assert abs(Decimal(r1['net_pnl']) - Decimal('48')) < Decimal('0.01')

    # 2. 10 seconds later, OKX spot ticks 52 -> 53 without any new 5m candle -> live chart updates to +62 CNY!
    day17_t2 = datetime(2026, 12, 17, 15, 5, 10, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_t2)
    spot_state['px'] = Decimal('53')
    r2 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert abs(Decimal(r2['net_pnl']) - Decimal('62')) < Decimal('0.01')
    assert r2['seq'] > r1['seq']

    # 3. Cross midnight to 2026-12-18 00:02: seq resets cleanly for Day 2, and SSE with stale client_date=2026-12-17&after_seq=999 resets!
    day18_t0 = datetime(2026, 12, 18, 0, 2, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day18_t0)
    monkeypatch.setattr(fx_mod, 'now', lambda: day18_t0)
    _seed_fx(date(2026, 12, 17), date(2026, 12, 18), '7.00', '7.00')
    r_day2 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r_day2['date'] == '2026-12-18'
    assert r_day2['seq'] >= 1 and r_day2['seq'] <= 5

    with client.stream(
        'GET',
        '/api/portfolio/live-pnl/stream?display_currency=CNY&after_seq=999&client_date=2026-12-17',
    ) as resp:
        assert resp.status_code == 200
        snap = None
        for line in resp.iter_lines():
            if line.startswith('data:'):
                snap = json.loads(line.split(':', 1)[1].strip())
                break
        assert snap is not None
        assert snap['date'] == '2026-12-18'
        assert len(snap['points']) >= 1


def test_final_review_no_future_nav_or_fx_occurrence_flow_fx_and_sub60s_final_point(client, monkeypatch):
    """Final review regression:
    1. Official evening NAV constant_pnl is NEVER leaked onto earlier intraday bars (not at idx=1, not at 15:00/18:00).
    2. EOD FX (no intraday FX history) is NEVER leaked onto earlier intraday bars; intraday bars carry opening FX
       with fx_estimated=True.
    3. External inflow FX is fixed at occurrence-time available FX (never retroactively rewritten by EOD FX).
    4. Initial build when `now` is <60s after last bar STILL appends final correction point so points[-1] == net_pnl.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    # Now is ONLY 15 seconds after the last intraday bar (18:00:00 -> 18:00:15)!
    now_sub60 = datetime(2026, 12, 17, 18, 0, 15, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: now_sub60)
    monkeypatch.setattr(fx_mod, 'now', lambda: now_sub60)

    # Opening FX 7.00; EOD daily FX 7.10 with midnight date-only timestamp (unknown intraday FX history!)
    with Session.begin() as s:
        fx_mod.save_historical_fx_day(s, date(2026, 12, 16), {
            'date': '2026-12-16', 'fx_as_of_date': '2026-12-16', 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.00'},
            'source': 'TestFX', 'as_of': '2026-12-16T00:00:00+00:00', 'fetched_at': '2026-12-16T16:00:00+00:00',
            'is_estimated': False, 'estimated_currencies': [],
        })
        fx_mod.save_historical_fx_day(s, date(2026, 12, 17), {
            'date': '2026-12-17', 'fx_as_of_date': '2026-12-17', 'base': 'USD',
            'rates': {'USD': '1', 'USDT': '1', 'CNY': '7.10'},
            'source': 'TestFX', 'as_of': '2026-12-17T00:00:00+00:00', 'fetched_at': '2026-12-17T00:00:00+00:00',
            'is_estimated': False, 'estimated_currencies': [],
        })

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007466',
                'value': '1000', 'quantity': '500', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007466',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    # External inflow +100 USD at 10:00 (when only opening FX 7.00 is known -> fixed at 700 CNY!)
    assert client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AMZN', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AMZN',
        'action_type': 'buy_external', 'occurred_at': '2026-12-17T10:00:00+08:00',
        'quantity': '0.5', 'price': '200', 'amount': '100', 'fee': '0',
    }).status_code == 200

    # 007466 official NAV already published (+20 CNY), AMZN flat at 200 with bars at 02:00, 15:00, 18:00
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('2.00')), (date(2026, 12, 17), Decimal('2.04'))],
    )
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (now_sub60, {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 2, 0, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 15, 0, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 18, 0, tzinfo=BJ_TZ), Decimal('200')),
            ],
            Decimal('200'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    res = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    pts = res['points']

    # 1. All intraday points BEFORE final correction point MUST have ZERO official NAV (+20) and ZERO EOD FX (7.10)!
    intraday_bars = pts[:-1]
    assert len(intraday_bars) >= 4  # 00:00, 02:00, 10:00 (flow), 15:00, 18:00
    for p in intraday_bars:
        assert Decimal(p['cn_fund']) == Decimal('0'), f'Leaked official NAV onto {p["t"]}'
        assert Decimal(p['fx']) == Decimal('0'), f'Leaked EOD FX onto {p["t"]}'
        if p['t'] != '00:00':
            assert p['fx_estimated'] is True
            assert p['fx_as_of_date'] == '2026-12-16'

    # 2. At 10:00 inflow point: total_assets jumped by +700 CNY, net_flow fixed at +700 CNY, net_pnl stays 0!
    pt_10 = next(p for p in intraday_bars if p['t'] == '10:00')
    assert abs(Decimal(pt_10['net_flow']) - Decimal('700')) < Decimal('0.01')
    assert Decimal(pt_10['net_pnl']) == Decimal('0')

    # 3. Even though `now` is only 15s (<60s!) after 18:00:00 bar, final correction point MUST be appended!
    # Final totals: opening=2400 (1000+1400), closing=3150 (1020 + 300*7.10=2130), fixed flow=700
    # Final net_pnl = 3150 - 2400 - 700 = +50 CNY (+20 CNY official NAV + 30 CNY FX on 300 USD!)
    final_pt = pts[-1]
    assert abs(Decimal(res['net_pnl']) - Decimal('50')) < Decimal('0.01')
    assert abs(Decimal(final_pt['net_pnl']) - Decimal(res['net_pnl'])) < Decimal('0.001')
    assert abs(Decimal(final_pt['total_assets']) - Decimal(res['total_assets'])) < Decimal('0.001')
    assert abs(Decimal(final_pt['cn_fund']) - Decimal('20')) < Decimal('0.01')
    assert abs(Decimal(final_pt['fx']) - Decimal('30')) < Decimal('0.01')
    assert final_pt['marker'] is not None
    assert res['data_quality']['fx_is_estimated'] is True
    assert res['data_quality']['flow_fx_estimated'] is True


def test_cold_start_reuses_same_day_calendar_trusted_data_without_overwriting_fresh(client, monkeypatch):
    """Cold-start resilience (100% network-isolated):
    1. When live Yahoo times out on cold start (empty in-memory quote cache), reuse same-day persisted
       `pnlcal` per-asset trusted data with original timestamp & explicit stale warning.
    2. Assets without trusted same-day `pnlcal` data (missing today, or only yesterday's doc) remain honestly unvalued.
    3. When live Yahoo subsequently returns fresher data, it is NEVER overwritten by older persisted calendar data.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 14, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
                'value': '450', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'BRK-B',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'NVDA',
                'value': '150', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'NVDA',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007466',
                'value': '1000', 'quantity': '500', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007466',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    # Seed persisted same-day `pnlcal` docs for USD (AMZN trusted, BRK-B missing) & CNY (007466 feeder_estimate),
    # plus YESTERDAY'S `pnlcal` doc for NVDA (must NOT be reused for today!).
    with Session.begin() as s:
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'USD', '2026-12-17'), {
            'date': '2026-12-17',
            'currency': 'USD',
            'updated_at': '2026-12-17T04:05:00+08:00',
            'assets': [
                {
                    'asset_key': 'stock:US:USD:AMZN',
                    'symbol': 'AMZN',
                    'quantity': '1',
                    'quantity_basis': 'manual_snapshot',
                    'ref_price': '200',
                    'end_price': '205',
                    'pnl': '5',
                    'status': 'provisional',
                    'valuation_tier': 'market_quote',
                    'points': [
                        {'t': '02:00', 'price': '202', 'pnl': '2'},
                        {'t': '04:00', 'price': '205', 'pnl': '5'},
                    ],
                },
                {
                    'asset_key': 'stock:US:USD:BRK-B',
                    'symbol': 'BRK-B',
                    'quantity': '1',
                    'quantity_basis': 'manual_snapshot',
                    'ref_price': None,
                    'end_price': None,
                    'pnl': None,
                    'status': 'missing',
                    'valuation_tier': 'unvalued',
                    'points': [],
                },
            ],
        })
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'USD', '2026-12-16'), {
            'date': '2026-12-16',
            'currency': 'USD',
            'updated_at': '2026-12-16T22:00:00+08:00',
            'assets': [
                {
                    'asset_key': 'stock:US:USD:NVDA',
                    'symbol': 'NVDA',
                    'quantity': '1',
                    'quantity_basis': 'manual_snapshot',
                    'ref_price': '150',
                    'end_price': '155',
                    'pnl': '5',
                    'status': 'ok',
                    'valuation_tier': 'market_quote',
                    'points': [{'t': '04:00', 'price': '155', 'pnl': '5'}],
                },
            ],
        })
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'CNY', '2026-12-17'), {
            'date': '2026-12-17',
            'currency': 'CNY',
            'updated_at': '2026-12-17T11:30:00+08:00',
            'assets': [
                {
                    'asset_key': 'fund:FUND_CN:CNY:007466',
                    'symbol': '007466',
                    'quantity': '500',
                    'quantity_basis': 'manual_snapshot',
                    'ref_price': '2',
                    'end_price': '2.038',
                    'pnl': '19',
                    'status': 'provisional',
                    'valuation_tier': 'feeder_estimate',
                    'proxy_symbol': '512890.SS',
                    'proxy_ratio': '0.95',
                    'proxy_return_pct': '2.00',
                    'proxy_last_time': '2026-12-17T11:25:00+08:00',
                    'official_nav_date': '2026-12-16',
                    'points': [],
                },
            ],
        })

    # Eastmoney works for 007466 prev NAV; ALL Yahoo symbols suffer cold-start TLS handshake timeout!
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('2.00'))],
    )
    live_mode = {'amzn_ok': False}

    def fake_yahoo(sym, range_str='10d'):
        if sym == 'AMZN' and live_mode['amzn_ok']:
            pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
            return (
                [
                    (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                    (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('210')),  # Fresher live +10 USD!
                ],
                Decimal('200'),
            )
        raise TimeoutError(f'TLS handshake timed out for {sym}')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # 1. Cold start under full Yahoo outage: AMZN & 007466 reuse same-day calendar with original times & stale warnings;
    #    BRK-B (missing today) & NVDA (only yesterday) MUST remain honestly unvalued!
    r_cold = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    unvalued_syms = {u['symbol'] for u in r_cold['coverage']['unvalued_items']}
    assert unvalued_syms == {'BRK-B', 'NVDA'}
    assert r_cold['is_complete_portfolio'] is False
    assert r_cold['total_assets'] is None
    assert all(p['total_assets'] is None and p['is_partial'] is True for p in r_cold['points'])
    # Covered PnL = AMZN (+5 USD * 7 = +35 CNY) + 007466 (+19 CNY) = +54 CNY
    assert abs(Decimal(r_cold['covered_net_pnl']) - Decimal('54')) < Decimal('0.01')
    assert abs(Decimal(r_cold['breakdown']['equity']) - Decimal('35')) < Decimal('0.01')
    assert abs(Decimal(r_cold['breakdown']['cn_fund']) - Decimal('19')) < Decimal('0.01')
    # Original timestamps & explicit stale warnings preserved!
    warns = r_cold['data_quality']['stale_warnings']
    assert any('AMZN' in w and '04:00' in w and '日历' in w for w in warns)
    assert any('512890.SS' in w and '11:25' in w and '日历' in w for w in warns)
    assert r_cold['data_quality']['latest_quote_at'].startswith('2026-12-17T11:25:00')

    # 2. Live Yahoo recovers for AMZN at 210 (+10 USD = +70 CNY): fresher live quote MUST win (never overwritten by 205)!
    live_mode['amzn_ok'] = True
    r_fresh = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert abs(Decimal(r_fresh['breakdown']['equity']) - Decimal('70')) < Decimal('0.01')
    assert not any('AMZN' in w and '日历' in w for w in r_fresh['data_quality']['stale_warnings'])


def test_coverage_change_rebuilds_clean_curve_no_pseudo_jump_and_sse_full_replace(client, monkeypatch):
    """Coverage consistency & clean rebuild (100% network-isolated):
    Reproduces 11-missing -> 7-missing -> 0-missing recovery sequence:
    1. Partial samples NEVER connect points across differing coverage scopes and keep `points[].total_assets = None`.
    2. When missing assets recover, backend bumps `curve_version` and rebuilds a clean curve from 00:00
       with ALL points on the full asset scope (zero 1000 -> 2435 -> 5620 pseudo-jump!).
    3. SSE stream sends a full replacement `snapshot` (`replace_points=True`) to clients with an older `curve_version`.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    t1 = datetime(2026, 12, 17, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t1)
    monkeypatch.setattr(fx_mod, 'now', lambda: t1)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    # 3 holdings: 007466 (1000 CNY) + AMZN (200 USD = 1400 CNY) + BRK-B (450 USD = 3150 CNY) => full opening = 5550 CNY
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
                'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
                'value': '200', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'AMZN',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
            {
                'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
                'value': '450', 'quantity': '1', 'asset_type': 'stock',
                'market': 'US', 'market_symbol': 'BRK-B',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('2.00'))],
    )
    avail = {'AMZN': False, 'BRK-B': False}

    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (pnl_calendar.now(), {'dividends': {}, 'splits': {}})
        if sym == '512890.SS':
            return (
                [
                    (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                    (datetime(2026, 12, 17, 9, 45, tzinfo=BJ_TZ), Decimal('1.00')),  # flat 007466 -> 1000 CNY
                ],
                Decimal('1.00'),
            )
        if not avail.get(sym, False):
            raise TimeoutError(f'TLS timeout for {sym}')
        if sym == 'AMZN':
            return (
                [
                    (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                    (datetime(2026, 12, 17, 2, 0, tzinfo=BJ_TZ), Decimal('202')),
                    (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('205')),  # +5 USD = +35 CNY
                ],
                Decimal('200'),
            )
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('450')),
                (datetime(2026, 12, 17, 2, 0, tzinfo=BJ_TZ), Decimal('452')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('455')),  # +5 USD = +35 CNY
            ],
            Decimal('450'),
        )

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # Sample 1 (10:00): BOTH US stocks timeout -> only 007466 (~1000 CNY) covered
    r1 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r1['is_complete_portfolio'] is False
    assert r1['total_assets'] is None
    assert r1['coverage']['unvalued_count'] == 2
    assert r1['curve_version'] == 1
    assert all(p['total_assets'] is None and p['is_partial'] is True for p in r1['points'])
    assert all(abs(Decimal(p['covered_total_assets']) - Decimal('1000')) < Decimal('1') for p in r1['points'])
    seq_v1 = r1['seq']

    # Sample 2 (10:05): AMZN recovers (~2435 CNY covered), BRK-B still missing -> MUST rebuild cleanly (curve_version=2)!
    t2 = datetime(2026, 12, 17, 10, 5, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t2)
    avail['AMZN'] = True
    r2 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r2['is_complete_portfolio'] is False
    assert r2['total_assets'] is None
    assert r2['coverage']['unvalued_count'] == 1
    assert r2['curve_version'] == 2
    assert r2['coverage_sig'] != r1['coverage_sig']
    assert all(p['total_assets'] is None and p['is_partial'] is True for p in r2['points'])
    # Zero leftover ~1000 points stitched into ~2400 curve!
    assert all(Decimal(p['covered_total_assets']) >= Decimal('2400') for p in r2['points'])

    # Sample 3 (10:10): BRK-B also recovers -> full coverage (5550 -> 5620 CNY), MUST rebuild cleanly (curve_version=3)!
    t3 = datetime(2026, 12, 17, 10, 10, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t3)
    avail['BRK-B'] = True
    r3 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r3['is_complete_portfolio'] is True
    assert r3['coverage']['unvalued_count'] == 0
    assert r3['curve_version'] == 3
    assert abs(Decimal(r3['opening_total']) - Decimal('5550')) < Decimal('0.01')
    assert abs(Decimal(r3['total_assets']) - Decimal('5620')) < Decimal('0.01')
    assert abs(Decimal(r3['net_pnl']) - Decimal('70')) < Decimal('0.01')
    # Every single point is on the FULL 3-asset scope (zero 1000 or 2435 -> 5620 pseudo-jump!)
    assert all(p['is_partial'] is False and p['total_assets'] is not None for p in r3['points'])
    assert abs(Decimal(r3['points'][0]['total_assets']) - Decimal('5550')) < Decimal('0.01')
    assert abs(Decimal(r3['points'][-1]['total_assets']) - Decimal('5620')) < Decimal('0.01')
    assert all(Decimal(p['total_assets']) >= Decimal('5550') for p in r3['points'])

    # SSE client reconnecting with stale curve_version=1 MUST receive full clean replacement snapshot!
    with client.stream(
        'GET',
        f'/api/portfolio/live-pnl/stream?display_currency=CNY&after_seq={seq_v1}&client_date=2026-12-17&client_curve_version=1',
    ) as resp:
        assert resp.status_code == 200
        snap = None
        for line in resp.iter_lines():
            if line.startswith('data:'):
                snap = json.loads(line.split(':', 1)[1].strip())
                break
        assert snap is not None
        assert snap['replace_points'] is True
        assert snap['curve_version'] == 3
        assert len(snap['points']) == len(r3['points'])
        assert abs(Decimal(snap['points'][0]['total_assets']) - Decimal('5550')) < Decimal('0.01')

    # SSE client already on latest curve_version=3 with after_seq=1 receives normal incremental replay!
    with client.stream(
        'GET',
        '/api/portfolio/live-pnl/stream?display_currency=CNY&after_seq=1&client_date=2026-12-17&client_curve_version=3',
    ) as resp:
        assert resp.status_code == 200
        events = []
        cur_ev = None
        for line in resp.iter_lines():
            if line.startswith('event:'):
                cur_ev = line.split(':', 1)[1].strip()
            elif line.startswith('data:'):
                events.append((cur_ev, json.loads(line.split(':', 1)[1].strip())))
                if cur_ev == 'snapshot':
                    break
        snap_inc = next(d for ev, d in events if ev == 'snapshot')
        assert snap_inc['replace_points'] is False
        assert snap_inc['curve_version'] == 3
        assert all(p['seq'] > 1 for p in snap_inc['points'])


def test_prelaunch_carry_nav_status_label_distinguishes_weekend_closed_vs_waiting(client, monkeypatch):
    """Pre-launch fix 1: When feeder_count == 0 and funds are carry_nav, NEVER show '联接估算中（0 只估算...）';
    show '沿用最近净值' and distinguish weekend/closed vs waiting for official NAV.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    # 1. Saturday 2026-12-19 with 4 carry_nav CN funds -> '沿用最近净值（4 只休市）'
    sat_now = datetime(2026, 12, 19, 0, 57, 16, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: sat_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: sat_now)
    _seed_fx(date(2026, 12, 18), date(2026, 12, 19), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [
            {
                'account_id': None, 'currency': 'CNY', 'symbol': code,
                'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': code,
                'as_of': '2026-12-18T15:00:00+08:00',
            }
            for code in ('007028', '007169', '007466', '021550')
        ],
    }).status_code == 200

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 18), Decimal('1.00'))],
    )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': ([], Decimal('1.00')))

    sat_res = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert sat_res['is_complete_portfolio'] is True
    assert sat_res['fund_summary']['feeder_estimate_count'] == 0
    assert sat_res['fund_summary']['carry_closed_count'] == 4
    assert sat_res['fund_summary']['carry_waiting_count'] == 0
    assert sat_res['status_label'] == '沿用最近净值（4 只休市）'
    assert '联接估算中' not in sat_res['status_label']

    # 2. Weekday pure-bond carry_nav waiting for evening NAV -> '沿用最近净值（1 只待净值）'
    wk_doc = {
        'schema': portfolio_live.LIVE_SCHEMA_VERSION,
        'date': '2026-12-17',
        'latest_seq': 1,
        'curve_version': 1,
        'valued_count': 1,
        'fx_open': {'fx_as_of_date': '2026-12-16', 'rates': {'USD': '1', 'CNY': '7.00'}},
        'fx_close': {'fx_as_of_date': '2026-12-17', 'rates': {'USD': '1', 'CNY': '7.00'}},
        'per_currency': {
            'CNY': {
                'opening_total': '1000', 'closing_total': '1000', 'closing_total_no_fund_est': '1000',
                'cash_open': '0', 'cash_close': '0', 'net_flow': '0', 'flows': [],
                'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0',
                'tier_values': {'market_quote': '0', 'feeder_estimate': '0', 'carry_nav': '1000', 'official_nav': '0', 'cash': '0'},
            },
        },
        'fund_details': [{
            'asset_key': 'fund:FUND_CN:CNY:007169', 'fund_code': '007169', 'symbol': '007169', 'currency': 'CNY',
            'valuation_tier': 'carry_nav', 'valuation_label': '日更基金 · 待晚间净值',
            'quantity': '1000', 'quantity_basis': 'manual_snapshot', 'official_nav_date': '2026-12-16',
            'ref_nav': '1', 'current_nav': '1', 'market_value': '1000', 'pnl': '0', 'basis_text': '纯债', 'warning': None,
        }],
        'unvalued_items': [],
        'stale_warnings': [],
        'markers': [],
        'points': [],
        'updated_at': '2026-12-17T14:00:00+08:00',
    }
    wk_view = portfolio_live._convert_stored_live_doc(wk_doc, 'CNY')
    assert wk_view['fund_summary']['feeder_estimate_count'] == 0
    assert wk_view['fund_summary']['carry_closed_count'] == 0
    assert wk_view['fund_summary']['carry_waiting_count'] == 1
    assert wk_view['status_label'] == '沿用最近净值（1 只待净值）'


def test_prelaunch_today_portfolio_calendar_prefers_newer_complete_live_and_preserves_history(client, monkeypatch):
    """Pre-launch fix 2:
    1. Today's portfolio month cell & day detail share newer complete `portfolio_live` summary & curve even when
       older `pnlcal` was missing 2 assets; older asset rows are NOT fabricated and carry an explicit time-gap notice.
    2. When `portfolio_live` itself is incomplete, calendar MUST NOT fabricate completeness.
    3. Historical dates (< today) are NEVER altered by today's live preference.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    today_19 = datetime(2026, 12, 19, 0, 57, 16, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: today_19)
    monkeypatch.setattr(fx_mod, 'now', lambda: today_19)
    _seed_fx(date(2026, 12, 17), date(2026, 12, 18), '7.00', '7.00')
    _seed_fx(date(2026, 12, 18), date(2026, 12, 19), '7.00', '7.00')

    # Seed older incomplete `pnlcal` for TODAY (2026-12-19 @ 00:57:02, missing AMZN & BRK-B)
    # and a historical day (2026-12-18) plus complete newer `portfolio_live` for TODAY (@ 00:57:16, net_pnl=+70).
    with Session.begin() as s:
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'USD', '2026-12-19'), {
            'date': '2026-12-19', 'currency': 'USD', 'status': 'partial',
            'is_provisional': True, 'is_estimated': False,
            'opening_market_value': '0', 'closing_market_value': '0', 'cash_open': '0', 'cash_close': '0',
            'pnl': None, 'covered_count': 0, 'closed_count': 0, 'missing_count': 2, 'total_count': 2,
            'external_flows': [], 'timeline': [], 'updated_at': '2026-12-19T00:57:02+08:00',
            'assets': [
                {'asset_key': 'stock:US:USD:AMZN', 'symbol': 'AMZN', 'status': 'missing', 'valuation_tier': 'unvalued', 'pnl': None, 'points': [], 'error': 'timeout'},
                {'asset_key': 'stock:US:USD:BRK-B', 'symbol': 'BRK-B', 'status': 'missing', 'valuation_tier': 'unvalued', 'pnl': None, 'points': [], 'error': 'timeout'},
            ],
        })
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'CNY', '2026-12-19'), {
            'date': '2026-12-19', 'currency': 'CNY', 'status': 'closed',
            'is_provisional': True, 'is_estimated': False,
            'opening_market_value': '1000', 'closing_market_value': '1000', 'cash_open': '0', 'cash_close': '0',
            'pnl': '0', 'covered_count': 0, 'closed_count': 1, 'missing_count': 0, 'total_count': 1,
            'external_flows': [], 'timeline': [], 'updated_at': '2026-12-19T00:57:02+08:00',
            'assets': [
                {'asset_key': 'fund:FUND_CN:CNY:007169', 'symbol': '007169', 'market': 'FUND_CN', 'quantity': '1000', 'ref_price': '1', 'end_price': '1', 'status': 'closed', 'valuation_tier': 'carry_nav', 'pnl': '0', 'points': []},
            ],
        })
        # Historical day 2026-12-18 (complete calendar = +25 CNY; even if a different live doc existed, history stays calendar)
        portfolio_live._upsert_setting(s, pnl_calendar.day_setting_key('legacy', 'CNY', '2026-12-18'), {
            'date': '2026-12-18', 'currency': 'CNY', 'status': 'final',
            'is_provisional': False, 'is_estimated': False,
            'opening_market_value': '1000', 'closing_market_value': '1025', 'cash_open': '0', 'cash_close': '0',
            'pnl': '25', 'covered_count': 1, 'closed_count': 0, 'missing_count': 0, 'total_count': 1,
            'external_flows': [], 'timeline': [], 'updated_at': '2026-12-18T21:00:00+08:00',
            'assets': [
                {'asset_key': 'fund:FUND_CN:CNY:007169', 'symbol': '007169', 'market': 'FUND_CN', 'quantity': '1000', 'ref_price': '1', 'end_price': '1.025', 'status': 'ok', 'valuation_tier': 'official_nav', 'pnl': '25', 'points': []},
            ],
        })
        # Complete newer `portfolio_live` for TODAY 2026-12-19 @ 00:57:16 (seq 19, net_pnl = +70 CNY, total_assets = 5620)
        ts0 = int(datetime(2026, 12, 19, 0, 0, tzinfo=BJ_TZ).timestamp())
        ts1 = int(datetime(2026, 12, 19, 0, 57, tzinfo=BJ_TZ).timestamp())
        live_doc_today = {
            'schema': portfolio_live.LIVE_SCHEMA_VERSION,
            'date': '2026-12-19', 'latest_seq': 19, 'curve_version': 1, 'valued_count': 3,
            'fx_open': {'fx_as_of_date': '2026-12-18', 'rates': {'USD': '1', 'CNY': '7.00'}},
            'fx_close': {'fx_as_of_date': '2026-12-19', 'rates': {'USD': '1', 'CNY': '7.00'}},
            'per_currency': {
                'CNY': {'opening_total': '1000', 'closing_total': '1000', 'closing_total_no_fund_est': '1000', 'cash_open': '0', 'cash_close': '0', 'net_flow': '0', 'flows': [], 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0', 'tier_values': {'market_quote': '0', 'feeder_estimate': '0', 'carry_nav': '1000', 'official_nav': '0', 'cash': '0'}},
                'USD': {'opening_total': '650', 'closing_total': '660', 'closing_total_no_fund_est': '660', 'cash_open': '0', 'cash_close': '0', 'net_flow': '0', 'flows': [], 'cn_fund_pnl': '0', 'equity_pnl': '10', 'crypto_pnl': '0', 'tier_values': {'market_quote': '660', 'feeder_estimate': '0', 'carry_nav': '0', 'official_nav': '0', 'cash': '0'}},
            },
            'fund_details': [], 'unvalued_items': [], 'stale_warnings': [], 'markers': [],
            'points': [
                {'seq': 1, 'ts': ts0, 't': '00:00', 'backfilled': False, 'marker': None, 'fx': {'rates': {'USD': '1', 'CNY': '7.00'}, 'as_of_date': '2026-12-18'}, 'by_currency': {'CNY': {'opening_total': '1000', 'total_assets': '1000', 'total_assets_no_fund_est': '1000', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}, 'USD': {'opening_total': '650', 'total_assets': '650', 'total_assets_no_fund_est': '650', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}}},
                {'seq': 19, 'ts': ts1, 't': '00:57', 'backfilled': False, 'marker': None, 'fx': {'rates': {'USD': '1', 'CNY': '7.00'}, 'as_of_date': '2026-12-19'}, 'by_currency': {'CNY': {'opening_total': '1000', 'total_assets': '1000', 'total_assets_no_fund_est': '1000', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '0', 'crypto_pnl': '0'}, 'USD': {'opening_total': '650', 'total_assets': '660', 'total_assets_no_fund_est': '660', 'net_flow': '0', 'cn_fund_pnl': '0', 'equity_pnl': '10', 'crypto_pnl': '0'}}},
            ],
            'updated_at': '2026-12-19T00:57:16+08:00',
        }
        portfolio_live._upsert_setting(s, portfolio_live.live_setting_key('legacy', '2026-12-19'), live_doc_today)

    # 1. Today day detail & month cell MUST use complete live summary (+70 CNY, 5620) & curve, NOT empty header!
    day_19 = client.get('/api/calendar/day?date=2026-12-19&scope=portfolio&display_currency=CNY').json()
    assert day_19['summary_source'] == 'live'
    assert day_19['is_complete_portfolio'] is True
    assert abs(Decimal(day_19['net_pnl']) - Decimal('70')) < Decimal('0.01')
    assert abs(Decimal(day_19['closing_total']) - Decimal('5620')) < Decimal('0.01')
    assert abs(Decimal(day_19['timeline'][-1]['pnl']) - Decimal('70')) < Decimal('0.01')
    assert day_19['assets_stale'] is True
    assert day_19['assets_time_diff_sec'] == 14
    assert '00:57:16' in day_19['assets_stale_notice'] and '00:57:02' in day_19['assets_stale_notice'] and '缺 2 项' in day_19['assets_stale_notice']
    # Old missing asset rows are preserved honestly (NEVER fabricated!)
    amzn_row = next(a for a in day_19['assets'] if a['symbol'] == 'AMZN')
    assert amzn_row['status'] == 'missing' and amzn_row['pnl'] is None

    month_12 = client.get('/api/calendar/month?month=2026-12&scope=portfolio&display_currency=CNY').json()
    cell_19 = next(d for d in month_12['days'] if d['date'] == '2026-12-19')
    assert abs(Decimal(cell_19['net_pnl']) - Decimal('70')) < Decimal('0.01')
    assert abs(Decimal(cell_19['closing_total']) - Decimal('5620')) < Decimal('0.01')

    # 2. Historical day (2026-12-18) stays strictly on calendar data!
    day_18 = client.get('/api/calendar/day?date=2026-12-18&scope=portfolio&display_currency=CNY').json()
    assert day_18['summary_source'] == 'calendar'
    assert abs(Decimal(day_18['net_pnl']) - Decimal('25')) < Decimal('0.01')

    # 3. If live itself becomes incomplete (unvalued_items non-empty), calendar MUST NOT fabricate completeness!
    with Session.begin() as s:
        bad_live = dict(s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-19')).value)
        bad_live['unvalued_items'] = [{'asset_key': 'stock:US:USD:AMZN', 'symbol': 'AMZN', 'currency': 'USD', 'reason': 'timeout'}]
        portfolio_live._upsert_setting(s, portfolio_live.live_setting_key('legacy', '2026-12-19'), bad_live)

    day_19_bad = client.get('/api/calendar/day?date=2026-12-19&scope=portfolio&display_currency=CNY').json()
    assert day_19_bad['summary_source'] == 'calendar'
    assert day_19_bad['is_complete_portfolio'] is False
    assert day_19_bad['net_pnl'] is None


def test_p0_negative_autogenerated_dca_pending_never_fabricates_assets_or_flows(client, monkeypatch):
    """Negative test: auto-generated `pending` / `awaiting_nav` DCA executions from `generate_plan_schedule`
    have NO explicit deduction evidence (`deducted=False`) and MUST NOT fabricate in-transit assets,
    external inflows, cash deductions, or fake PnL in either live chart or PnL calendar.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 14, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(position_events, 'now', lambda: fixed_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    assert client.put('/api/portfolio/cash', json={'currency': 'CNY', 'amount': '1000', 'expected': None}).status_code == 200

    # Create BOTH external and cash-funded DCA plans due on 2026-12-17 -> auto-generates awaiting_nav executions!
    for fs in ('external', 'cash'):
        r_plan = client.post('/api/dca/plans', json={
            'asset_key': 'fund:FUND_CN:CNY:007466', 'symbol': '007466', 'display_name': '红利低波联接A',
            'currency': 'CNY', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
            'amount': '500', 'frequency': 'daily', 'funding_source': fs,
            'holiday_policy': 'next_trading_day', 'fee_rate': '0', 'start_date': '2026-12-17',
        })
        assert r_plan.status_code == 200, r_plan.text

    listed = client.get('/api/dca/plans').json()
    assert listed['pending_count'] == 2
    assert all(e['status'] in {'pending', 'awaiting_nav'} and e.get('deducted') is False for e in listed['executions'])

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 16), Decimal('2.00'))],
    )
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (fixed_now, {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2026, 12, 17, 14, 25, tzinfo=BJ_TZ), Decimal('1.02')),  # +2% -> +19 CNY on 500 sh
            ],
            Decimal('1.00'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # Refresh BOTH calendar and live chart: auto-generated schedules MUST have ZERO impact!
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_day = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_day = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()

    for view_name, view in (('calendar', cal_day), ('live', live_day)):
        assert view['is_complete_portfolio'] is True, view_name
        assert Decimal(view['in_transit']['total']) == Decimal('0'), view_name
        assert view['pending_verification_count'] == 0, view_name
        assert Decimal(view['net_flow']) == Decimal('0'), view_name
        assert abs(Decimal(view['opening_total']) - Decimal('2000')) < Decimal('0.001'), view_name
        tot_key = 'closing_total' if view_name == 'calendar' else 'total_assets'
        assert abs(Decimal(view[tot_key]) - Decimal('2019')) < Decimal('0.001'), view_name
        assert abs(Decimal(view['net_pnl']) - Decimal('19')) < Decimal('0.001'), view_name


def test_p0_dca_in_transit_cash_and_external_single_flow_exclusion_and_no_premature_exposure(client, monkeypatch):
    """Section 3.5 & 7.3:
    1. Explicitly deducted cash-funded DCA moves cash -> in-transit principal (0 fake PnL, 0 premature rise/fall),
       idempotent on duplicate /deduct, and confirmation on T+1 does NOT double-deduct cash.
    2. Explicitly deducted external subscription excludes external inflow ONCE on deduction day T (NOT again on T+1 confirm),
       and never exposes unconfirmed money to T's intraday return.
    3. Live chart and PnL calendar stay strictly aligned on both T and T+1.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    day17_now = datetime(2026, 12, 17, 14, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_now)
    monkeypatch.setattr(position_events, 'now', lambda: day17_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    assert client.put('/api/portfolio/cash', json={'currency': 'CNY', 'amount': '1000', 'expected': None}).status_code == 200

    # 1. Create cash-funded DCA plan & explicitly mark deducted at 2026-12-17 10:00 (500 CNY from cash)
    r_plan = client.post('/api/dca/plans', json={
        'asset_key': 'fund:FUND_CN:CNY:007466', 'symbol': '007466', 'display_name': '红利低波联接A',
        'currency': 'CNY', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'amount': '500', 'frequency': 'daily', 'funding_source': 'cash',
        'holiday_policy': 'next_trading_day', 'fee_rate': '0', 'start_date': '2026-12-17', 'max_periods': 1,
    })
    assert r_plan.status_code == 200
    ex_id = client.get('/api/dca/plans').json()['executions'][0]['id']

    r_ded = client.post(f'/api/dca/executions/{ex_id}/deduct', json={
        'deducted_at': '2026-12-17T10:00:00+08:00', 'effective_nav_date': '2026-12-17',
    })
    assert r_ded.status_code == 200, r_ded.text
    assert r_ded.json()['execution']['status'] == 'in_transit'
    # Idempotent repeat /deduct MUST NOT deduct cash twice!
    r_ded2 = client.post(f'/api/dca/executions/{ex_id}/deduct', json={
        'deducted_at': '2026-12-17T10:00:00+08:00', 'effective_nav_date': '2026-12-17',
    })
    assert r_ded2.status_code == 200

    # 2. Also submit an explicit external in-transit subscription (+600 CNY external at 11:00, unconfirmed)
    r_ext = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'buy_external', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T11:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'amount': '600', 'fee': '0',
    })
    assert r_ext.status_code == 200, r_ext.text
    ext_act_id = r_ext.json()['action']['id']

    navs = [(date(2026, 12, 16), Decimal('2.00'))]
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: list(navs))
    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (pnl_calendar.now(), {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2026, 12, 17, 14, 25, tzinfo=BJ_TZ), Decimal('1.02')),  # +2% -> +19 CNY on ONLY original 500 sh!
            ],
            Decimal('1.00'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # Day T (Dec 17 intraday before confirmation):
    # Opening = 1000 (500 sh) + 1000 (cash) = 2000
    # Closing = 1019 (500 sh @ 2.038) + 500 (remaining cash) + 1100 (500 cash DCA + 600 external in-transit) = 2619
    # Net flow = +600 (ONLY external!), Net PnL = 2619 - 2000 - 600 = +19 (ZERO premature exposure on the 1100 in-transit!)
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_17 = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_17 = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()

    assert abs(Decimal(live_17['opening_total']) - Decimal('2000')) < Decimal('0.001')
    assert abs(Decimal(live_17['total_assets']) - Decimal('2619')) < Decimal('0.001')
    assert abs(Decimal(live_17['net_flow']) - Decimal('600')) < Decimal('0.001')
    assert abs(Decimal(live_17['net_pnl']) - Decimal('19')) < Decimal('0.001')
    assert abs(Decimal(live_17['in_transit']['subscription_total']) - Decimal('1100')) < Decimal('0.001')
    assert Decimal(live_17['coverage']['in_transit_pct']) > Decimal('0')
    # Live chart & calendar parity!
    assert abs(Decimal(cal_17['opening_total']) - Decimal(live_17['opening_total'])) < Decimal('0.001')
    assert abs(Decimal(cal_17['closing_total']) - Decimal(live_17['total_assets'])) < Decimal('0.001')
    assert abs(Decimal(cal_17['net_flow']) - Decimal(live_17['net_flow'])) < Decimal('0.001')
    assert abs(Decimal(cal_17['net_pnl']) - Decimal(live_17['net_pnl'])) < Decimal('0.001')

    # Advance to Day T+1 (Dec 18 10:30): Dec 17 official NAV = 2.04, Dec 18 official NAV = 2.08
    day18_now = datetime(2026, 12, 18, 20, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day18_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day18_now)
    monkeypatch.setattr(position_events, 'now', lambda: day18_now)
    _seed_fx(date(2026, 12, 17), date(2026, 12, 18), '7.00', '7.00')
    navs.extend([(date(2026, 12, 17), Decimal('2.04')), (date(2026, 12, 18), Decimal('2.08'))])

    # Confirm BOTH cash DCA (500 @ 2.04) and external in-transit subscription (600 @ 2.04) on Dec 18!
    r_conf = client.post(f'/api/dca/executions/{ex_id}/confirm', json={'price': '2.04'})
    assert r_conf.status_code == 200, r_conf.text
    r_set = client.post(f'/api/position-actions/{ext_act_id}/settle', json={
        'price': '2.04', 'settled_at': '2026-12-18T10:30:00+08:00',
    })
    assert r_set.status_code == 200, r_set.text
    # Repeat settle is strictly idempotent (zero duplicate shares/flows!)
    assert client.post(f'/api/position-actions/{ext_act_id}/settle', json={'price': '2.04'}).status_code == 200

    # Day T+1 (Dec 18):
    # Confirmed total shares = 500 + 500/2.04 + 600/2.04 = 1039.21568627 shares @ 2.04 = 2120 CNY + 500 cash = 2620 opening!
    # External inflow (+600) MUST NOT be excluded a second time on Dec 18 (net_flow == 0)!
    # Cash MUST remain 500 (NOT 0 from double deduction)!
    # Dec 18 PnL = 1039.21568627 * (2.08 - 2.04) = +41.568627 CNY!
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-18', 'force': True}).status_code == 200
    cal_18 = client.get('/api/calendar/day?scope=portfolio&date=2026-12-18&display_currency=CNY').json()
    live_18 = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-18&display_currency=CNY').json()

    expected_pnl_18 = (Decimal('500') + (Decimal('500') / Decimal('2.04')).quantize(Decimal('0.00000001')) + (Decimal('600') / Decimal('2.04')).quantize(Decimal('0.00000001'))) * Decimal('0.04')
    assert Decimal(live_18['net_flow']) == Decimal('0')
    assert Decimal(live_18['in_transit']['total']) == Decimal('0')
    assert abs(Decimal(live_18['opening_total']) - Decimal('2620')) < Decimal('0.01')
    assert abs(Decimal(live_18['net_pnl']) - expected_pnl_18) < Decimal('0.01')
    assert abs(Decimal(cal_18['net_pnl']) - Decimal(live_18['net_pnl'])) < Decimal('0.01')
    assert abs(Decimal(cal_18['closing_total']) - Decimal(live_18['total_assets'])) < Decimal('0.01')

    # Re-verify Day T (Dec 17) recalculated after Dec 18 confirmation: external flow STILL counted ONLY ONCE (+600)!
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_17_post = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_17_post = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()
    assert abs(Decimal(live_17_post['net_flow']) - Decimal('600')) < Decimal('0.001')
    assert abs(Decimal(live_17_post['net_pnl']) - Decimal('20')) < Decimal('0.01')
    assert abs(Decimal(cal_17_post['net_flow']) - Decimal('600')) < Decimal('0.001')
    assert abs(Decimal(cal_17_post['net_pnl']) - Decimal('20')) < Decimal('0.01')


def test_p0_redemption_full_liquidation_stops_exposure_receivable_and_arrival_no_duplicate(client, monkeypatch):
    """Section 3.5 & 7.3:
    1. Full redemption (清仓, 0 remaining active holdings) on effective day T keeps opening principal,
       computes exact T PnL (+20 CNY), and places proceeds (1020 CNY) in receivable.
    2. Global GET /api/position-actions still exposes the in-transit redemption with correct symbol even with 0 holdings.
    3. On T+1 (still before arrival), even when fund crashes -10%, exposure is STOPPED -> net_pnl == 0!
    4. On T+2 arrival (/settle), receivable -> cash (or external outflow once for sell_withdraw) with ZERO duplication,
       and repeat /settle is strictly idempotent.
    5. Intraday stock full liquidation (AMZN 1 sh @ 200 sold at 02:00 @ 205) stops exposure to 04:00 jump to 220 -> net_pnl == +5.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    day17_now = datetime(2026, 12, 17, 20, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_now)
    monkeypatch.setattr(position_events, 'now', lambda: day17_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    # Single holding: 500 shares of 007466, 0 cash
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    # Full redemption (500 sh -> new_qty=0, archived=True) in-transit to cash, effective 2026-12-17
    r_red = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '500', 'price': '2.04', 'amount': '1020', 'fee': '0',
    })
    assert r_red.status_code == 200, r_red.text
    red_id = r_red.json()['action']['id']
    assert r_red.json()['action']['new_state']['archived'] is True

    # Global /api/position-actions (used by global in-transit UI entry when 0 holdings remain!) lists 007466 cleanly
    global_it = [a for a in client.get('/api/position-actions').json()['items'] if a.get('settlement_status') == 'in_transit']
    assert len(global_it) == 1 and global_it[0]['symbol'] == '007466' and global_it[0]['id'] == red_id

    navs = [
        (date(2026, 12, 16), Decimal('2.00')),
        (date(2026, 12, 17), Decimal('2.04')),
        (date(2026, 12, 18), Decimal('1.836')),  # -10% crash on T+1!
    ]
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: list(navs))
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': ([], Decimal('1.00')))

    # Day T (Dec 17): opening=1000, closing=1020 (receivable), net_pnl=+20 (NOT fake +1020!)
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_17 = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_17 = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()
    assert abs(Decimal(live_17['opening_total']) - Decimal('1000')) < Decimal('0.001')
    assert abs(Decimal(live_17['total_assets']) - Decimal('1020')) < Decimal('0.001')
    assert abs(Decimal(live_17['net_pnl']) - Decimal('20')) < Decimal('0.001')
    assert abs(Decimal(live_17['in_transit']['receivable_total']) - Decimal('1020')) < Decimal('0.001')
    assert abs(Decimal(cal_17['net_pnl']) - Decimal('20')) < Decimal('0.001')
    assert abs(Decimal(cal_17['closing_total']) - Decimal('1020')) < Decimal('0.001')

    # Day T+1 (Dec 18): fund crashes -10%, but redeemed shares STOPPED exposure -> receivable stays 1020, net_pnl == 0!
    day18_now = datetime(2026, 12, 18, 20, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day18_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day18_now)
    monkeypatch.setattr(position_events, 'now', lambda: day18_now)
    _seed_fx(date(2026, 12, 17), date(2026, 12, 18), '7.00', '7.00')

    assert client.post('/api/calendar/refresh', json={'date': '2026-12-18', 'force': True}).status_code == 200
    cal_18 = client.get('/api/calendar/day?scope=portfolio&date=2026-12-18&display_currency=CNY').json()
    live_18 = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-18&display_currency=CNY').json()
    assert abs(Decimal(live_18['opening_total']) - Decimal('1020')) < Decimal('0.001')
    assert abs(Decimal(live_18['total_assets']) - Decimal('1020')) < Decimal('0.001')
    assert Decimal(live_18['net_pnl']) == Decimal('0')
    assert abs(Decimal(live_18['in_transit']['receivable_total']) - Decimal('1020')) < Decimal('0.001')
    assert Decimal(cal_18['net_pnl']) == Decimal('0')
    assert abs(Decimal(cal_18['closing_total']) - Decimal('1020')) < Decimal('0.001')

    # Day T+2 (Dec 19): proceeds arrive in cash -> receivable drops to 0, cash rises to 1020, ZERO duplicate profit/cash!
    day19_now = datetime(2026, 12, 19, 11, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day19_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day19_now)
    monkeypatch.setattr(position_events, 'now', lambda: day19_now)
    _seed_fx(date(2026, 12, 18), date(2026, 12, 19), '7.00', '7.00')

    r_arr = client.post(f'/api/position-actions/{red_id}/settle', json={'settled_at': '2026-12-19T10:00:00+08:00'})
    assert r_arr.status_code == 200, r_arr.text
    # Repeat settle MUST be idempotent (never double-credit cash!)
    assert client.post(f'/api/position-actions/{red_id}/settle', json={'settled_at': '2026-12-19T10:00:00+08:00'}).status_code == 200

    assert client.post('/api/calendar/refresh', json={'date': '2026-12-19', 'force': True}).status_code == 200
    cal_19 = client.get('/api/calendar/day?scope=portfolio&date=2026-12-19&display_currency=CNY').json()
    live_19 = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-19&display_currency=CNY').json()
    assert abs(Decimal(live_19['opening_total']) - Decimal('1020')) < Decimal('0.001')
    assert abs(Decimal(live_19['total_assets']) - Decimal('1020')) < Decimal('0.001')
    assert Decimal(live_19['net_pnl']) == Decimal('0')
    assert Decimal(live_19['in_transit']['total']) == Decimal('0')
    assert Decimal(cal_19['net_pnl']) == Decimal('0')
    assert abs(Decimal(cal_19['closing_total']) - Decimal('1020')) < Decimal('0.001')

    # Verify sell_withdraw in-transit redemption: receivable on T & T+1, single external outflow (-510) on T+2 arrival!
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_now)
    monkeypatch.setattr(position_events, 'now', lambda: day17_now)
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007169',
            'value': '500', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007169',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    r_wd = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007169', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007169',
        'action_type': 'sell_withdraw', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '500', 'price': '1.02', 'amount': '510', 'fee': '0',
    })
    assert r_wd.status_code == 200, r_wd.text
    wd_id = r_wd.json()['action']['id']
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day19_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: day19_now)
    monkeypatch.setattr(position_events, 'now', lambda: day19_now)
    assert client.post(f'/api/position-actions/{wd_id}/settle', json={'settled_at': '2026-12-19T10:30:00+08:00'}).status_code == 200
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-19', 'force': True}).status_code == 200
    live_19_wd = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-19&display_currency=CNY').json()
    cal_19_wd = client.get('/api/calendar/day?scope=portfolio&date=2026-12-19&display_currency=CNY').json()
    # On Dec 19: opening = 1020 (007466 rec) + 510 (007169 rec) = 1530; closing = 1020 (cash); net_flow = -510 (ONCE) -> net_pnl = 0!
    assert abs(Decimal(live_19_wd['opening_total']) - Decimal('1530')) < Decimal('0.001')
    assert abs(Decimal(live_19_wd['total_assets']) - Decimal('1020')) < Decimal('0.001')
    assert abs(Decimal(live_19_wd['net_flow']) - Decimal('-510')) < Decimal('0.001')
    assert Decimal(live_19_wd['net_pnl']) == Decimal('0')
    assert abs(Decimal(cal_19_wd['net_flow']) - Decimal('-510')) < Decimal('0.001')
    assert Decimal(cal_19_wd['net_pnl']) == Decimal('0')

    # Also verify intraday stock full liquidation (AMZN 1 sh @ 200 sold at 02:00 @ 205, then jumps to 220 at 04:00)
    day17_us = datetime(2026, 12, 17, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: day17_us)
    monkeypatch.setattr(fx_mod, 'now', lambda: day17_us)
    monkeypatch.setattr(position_events, 'now', lambda: day17_us)
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'USD', 'symbol': 'AMZN',
            'value': '200', 'quantity': '1', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'AMZN',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    assert client.post('/api/position-actions', json={
        'currency': 'USD', 'symbol': 'AMZN', 'asset_type': 'stock', 'market': 'US', 'market_symbol': 'AMZN',
        'action_type': 'sell_withdraw', 'settlement_status': 'settled',
        'occurred_at': '2026-12-17T02:00:00+08:00',
        'quantity': '1', 'price': '205', 'amount': '205', 'fee': '0',
    }).status_code == 200

    def fake_yahoo_amzn(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (day17_us, {'dividends': {}, 'splits': {}})
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 2, 0, tzinfo=BJ_TZ), Decimal('205')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('220')),  # After liquidation: 0 exposure!
            ],
            Decimal('200'),
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo_amzn)
    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_usd = client.get('/api/calendar/day?date=2026-12-17&currency=USD').json()
    assert abs(Decimal(cal_usd['pnl']) - Decimal('5')) < Decimal('0.001')
    assert abs(Decimal(cal_usd['opening_total']) - Decimal('200')) < Decimal('0.001')
    assert abs(Decimal(cal_usd['closing_total']) - Decimal('0')) < Decimal('0.001')
    assert abs(Decimal(cal_usd['net_flow']) - Decimal('-205')) < Decimal('0.001')


def test_p0_negative_redemption_guards_and_insufficient_info_pending_verification(client, monkeypatch):
    """Negative validation & Section 3.5 insufficient-info guard:
    1. Reject in-transit redemption when holding is missing/0, quantity is unknown (None), qty > holding,
       effective_nav_date is in the future (e.g. after 15:00 -> T+1), or timestamps are reversed.
    2. When stored in-transit DCA or redemption lacks funding_source / effective date / proceeds,
       BOTH live chart and PnL calendar flag `pending_verification` honestly and NEVER guess data.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    fixed_now = datetime(2026, 12, 17, 15, 30, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(position_events, 'now', lambda: fixed_now)
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00', '7.00')

    # 1. Reject in-transit redemption on empty/non-existent holding (no fabricated receivable!)
    r_empty = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '100', 'price': '2.00', 'amount': '200',
    })
    assert r_empty.status_code == 422 and '无有效持仓' in r_empty.text

    # 2. Reject in-transit redemption when holding has unknown quantity (quantity=None)
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007028',
            'value': '1000', 'quantity': None, 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007028',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200
    r_unk = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007028', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007028',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '100', 'price': '2.00', 'amount': '200',
    })
    assert r_unk.status_code == 422 and '未知' in r_unk.text

    # Seed valid 500-share holding for 007466
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '007466',
            'value': '1000', 'quantity': '500', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007466',
            'as_of': '2026-12-16T15:00:00+08:00',
        }],
    }).status_code == 200

    # 3. Reject over-redemption (600 > 500)
    r_over = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'quantity': '600', 'price': '2.00', 'amount': '1200',
    })
    assert r_over.status_code == 422 and '超过当前持仓份额' in r_over.text

    # 4. Reject future effective_nav_date (after 15:00 today -> T+1 = 2026-12-18 > today 2026-12-17) without touching shares!
    r_fut = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'sell_cash', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T15:10:00+08:00',  # auto-computes nav_date = 2026-12-18 (future!)
        'quantity': '200',
    })
    assert r_fut.status_code == 422 and '未来交易日' in r_fut.text

    # 5. Reject reversed timestamps on settle (settled_at earlier than occurred_at)
    r_ok_sub = client.post('/api/position-actions', json={
        'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
        'action_type': 'buy_external', 'settlement_status': 'in_transit',
        'occurred_at': '2026-12-17T14:00:00+08:00', 'effective_nav_date': '2026-12-17',
        'amount': '300', 'fee': '0',
    })
    assert r_ok_sub.status_code == 200
    sub_id = r_ok_sub.json()['action']['id']
    r_rev_ts = client.post(f'/api/position-actions/{sub_id}/settle', json={
        'price': '2.00', 'settled_at': '2026-12-17T10:00:00+08:00',
    })
    assert r_rev_ts.status_code == 422 and '不能早于' in r_rev_ts.text
    # Revert the temporary test subscription so we isolate pending_verification cleanly below
    assert client.post(f'/api/position-actions/{sub_id}/revert').status_code == 200

    # 6. Insufficient-info records (missing funding_source on deducted DCA & missing proceeds on past-effective redemption):
    #    MUST be flagged in `pending_verification` in BOTH live chart and calendar, NEVER guessed!
    with Session.begin() as s:
        position_events.save_dca_execs(s, 'legacy', [{
            'id': 'dca-bad-1', 'plan_id': 'p1', 'asset_key': 'fund:FUND_CN:CNY:007466',
            'symbol': '007466', 'currency': 'CNY', 'market': 'FUND_CN',
            'status': 'in_transit', 'deducted': True,
            'funding_source': None,  # Missing funding source!
            'deducted_at': '2026-12-17T10:00:00+08:00',
            'effective_nav_date': '2026-12-17',
            'amount': '500', 'deducted_amount': '500',
        }])
        acts = position_events.load_position_actions(s, 'legacy')
        acts.append({
            'id': 'red-bad-1', 'account_id': 'unassigned:CNY', 'asset_key': 'fund:FUND_CN:CNY:007466',
            'currency': 'CNY', 'symbol': '007466', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_symbol': '007466',
            'action_type': 'sell_cash', 'settlement_status': 'in_transit',
            'occurred_at': '2026-12-16T14:00:00+08:00', 'effective_nav_date': '2026-12-16',
            'quantity': '100', 'price': None, 'amount': None, 'fee': '0',  # Past effective day 12-16 with NO amount & NO NAV!
            'snapshot_id': None, 'reverted': False,
        })
        position_events.save_position_actions(s, 'legacy', acts)

    # Provide NAV for 12-15 (NOT 12-16, so 12-16 redemption has no official NAV!) and 007466/007028 baseline
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(date(2026, 12, 15), Decimal('2.00'))],
    )
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': ([], Decimal('1.00')))

    assert client.post('/api/calendar/refresh', json={'date': '2026-12-17', 'force': True}).status_code == 200
    cal_ver = client.get('/api/calendar/day?scope=portfolio&date=2026-12-17&display_currency=CNY').json()
    live_ver = client.post('/api/portfolio/live-pnl/refresh?date=2026-12-17&display_currency=CNY').json()

    for name, view in (('calendar', cal_ver), ('live', live_ver)):
        assert view['is_complete_portfolio'] is False, name
        assert view['net_pnl'] is None, name
        assert view['pending_verification_count'] == 2, name
        reasons = ' | '.join(item['reason'] for item in view['pending_verification'])
        assert '资金来源' in reasons and '待核对' in reasons, name
        assert '正式净值' in reasons and '未猜测' in reasons, name
        # Missing-info records MUST NOT be guessed into in_transit or external flow!
        assert Decimal(view['in_transit']['total']) == Decimal('0'), name
        assert Decimal(view['net_flow']) == Decimal('0'), name
    assert '待核对' in live_ver['status_label']


def test_p0_shadow_verify_script_weekend_honesty_and_trading_day_checks():
    """Section 7.4: Lightweight read-only shadow verifier checks quote timestamps, NAV switch, and
    calendar parity on trading days, and NEVER claims a live pass on weekends/holidays.
    """
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[1] / 'scripts' / 'shadow_verify_portfolio_live.py'
    spec = importlib.util.spec_from_file_location('shadow_verify_portfolio_live', script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. Weekend (Saturday 2026-12-19) -> NON_TRADING_DAY_SKIPPED, live_trading_verified=False!
    wk_live = {
        'CNY': {
            'status': 'provisional', 'status_label': '沿用最近净值（4 只休市）',
            'is_complete_portfolio': True, 'net_pnl': '0', 'total_assets': '5000',
            'breakdown': {'cn_fund': '0', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'fund_summary': {'total_count': 4, 'feeder_estimate_count': 0, 'carry_closed_count': 4, 'carry_waiting_count': 0, 'official_nav_count': 0},
            'fund_details': [], 'coverage': {'unvalued_count': 0}, 'pending_verification_count': 0,
            'in_transit': {'total': '0'}, 'markers': [], 'available_modes': ['live'],
            'points': [{'t': '00:00', 'net_pnl': '0'}, {'t': '12:00', 'net_pnl': '0'}],
            'data_quality': {'latest_quote_at': None, 'stale_warnings': []},
            'updated_at': '2026-12-19T12:00:00+08:00',
        },
    }
    wk_cal = {
        'CNY': {
            'summary_source': 'live', 'is_complete_portfolio': True,
            'net_pnl': '0', 'closing_total': '5000',
            'timeline': [{'t': '00:00', 'pnl': '0'}, {'t': '12:00', 'pnl': '0'}],
        },
    }
    r_wk = mod.build_shadow_report(
        wk_live, wk_cal,
        target_day=date(2026, 12, 19),
        checked_at_bj=datetime(2026, 12, 19, 13, 0, tzinfo=BJ_TZ),
        is_cn_trading_day=False,
    )
    assert r_wk['verdict'] == 'NON_TRADING_DAY_SKIPPED'
    assert r_wk['live_trading_verified'] is False
    assert r_wk['read_only'] is True
    assert any('非境内交易日' in w for w in r_wk['warnings'])

    # 2. Trading day active session with fresh quote -> TRADING_DAY_INTRADAY_OK (still awaits evening NAV)
    td_live = {
        'CNY': {
            'status': 'estimated', 'status_label': '联接估算中（1 只估算，1 只待净值）',
            'is_complete_portfolio': True, 'net_pnl': '19', 'total_assets': '2019',
            'breakdown': {'cn_fund': '19', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'fund_summary': {'total_count': 2, 'feeder_estimate_count': 1, 'carry_closed_count': 0, 'carry_waiting_count': 1, 'official_nav_count': 0},
            'fund_details': [{
                'fund_code': '007466', 'symbol': '007466', 'valuation_tier': 'feeder_estimate',
                'valuation_label': '联接盘中估算', 'proxy_symbol': '512890.SS',
                'proxy_last_time': '2026-12-17T14:28:00+08:00', 'official_nav_date': '2026-12-16',
            }],
            'coverage': {'unvalued_count': 0}, 'pending_verification_count': 0,
            'in_transit': {'total': '0'}, 'markers': [], 'available_modes': ['estimate'],
            'points': [{'t': '00:00', 'net_pnl': '0'}, {'t': '14:30', 'net_pnl': '19'}],
            'data_quality': {'latest_quote_at': '2026-12-17T14:28:00+08:00', 'stale_warnings': []},
            'updated_at': '2026-12-17T14:30:00+08:00',
        },
    }
    td_cal = {
        'CNY': {
            'summary_source': 'live', 'is_complete_portfolio': True,
            'net_pnl': '19', 'closing_total': '2019',
            'timeline': [{'t': '00:00', 'pnl': '0'}, {'t': '14:30', 'pnl': '19'}],
        },
    }
    r_intra = mod.build_shadow_report(
        td_live, td_cal,
        target_day=date(2026, 12, 17),
        checked_at_bj=datetime(2026, 12, 17, 14, 30, tzinfo=BJ_TZ),
        is_cn_trading_day=True,
    )
    assert r_intra['verdict'] == 'TRADING_DAY_INTRADAY_OK'
    assert r_intra['live_trading_verified'] is False
    assert r_intra['quote_freshness']['quote_lag_sec'] == 120
    assert r_intra['issues'] == []

    # 3. Stale quote > 5 min during active session -> FAIL!
    r_stale = mod.build_shadow_report(
        td_live, td_cal,
        target_day=date(2026, 12, 17),
        checked_at_bj=datetime(2026, 12, 17, 14, 40, tzinfo=BJ_TZ),  # 12 min lag!
        is_cn_trading_day=True,
    )
    assert r_stale['verdict'] == 'FAIL'
    assert any('报价延迟' in i for i in r_stale['issues'])

    # 4. Evening fully settled with official NAV + single 净值校正 marker + parity -> TRADING_DAY_SETTLED_PASS!
    ev_live = {
        'CNY': {
            'status': 'provisional', 'status_label': '今日实时暂估',
            'is_complete_portfolio': True, 'net_pnl': '25', 'total_assets': '2025',
            'breakdown': {'cn_fund': '25', 'equity': '0', 'crypto': '0', 'fx': '0'},
            'fund_summary': {'total_count': 2, 'feeder_estimate_count': 0, 'carry_closed_count': 0, 'carry_waiting_count': 0, 'official_nav_count': 2},
            'fund_details': [
                {'fund_code': '007466', 'symbol': '007466', 'valuation_tier': 'official_nav', 'valuation_label': '官方净值已确认', 'official_nav_date': '2026-12-17', 'settlement_delta': '1'},
                {'fund_code': '007169', 'symbol': '007169', 'valuation_tier': 'official_nav', 'valuation_label': '官方净值已确认', 'official_nav_date': '2026-12-17', 'settlement_delta': '5'},
            ],
            'coverage': {'unvalued_count': 0}, 'pending_verification_count': 0,
            'in_transit': {'total': '0'},
            'markers': [{'kind': 'nav_settlement', 'label': '净值校正', 'funds': ['007466', '007169']}],
            'available_modes': ['settled', 'estimate'],
            'points': [{'t': '00:00', 'net_pnl': '0'}, {'t': '20:30', 'net_pnl': '25'}],
            'data_quality': {'latest_quote_at': '2026-12-17T15:00:00+08:00', 'stale_warnings': []},
            'updated_at': '2026-12-17T20:30:00+08:00',
        },
    }
    ev_cal = {
        'CNY': {
            'summary_source': 'live', 'is_complete_portfolio': True,
            'net_pnl': '25', 'closing_total': '2025',
            'timeline': [{'t': '00:00', 'pnl': '0'}, {'t': '20:30', 'pnl': '25'}],
        },
    }
    r_pass = mod.build_shadow_report(
        ev_live, ev_cal,
        target_day=date(2026, 12, 17),
        checked_at_bj=datetime(2026, 12, 17, 20, 35, tzinfo=BJ_TZ),
        is_cn_trading_day=True,
    )
    assert r_pass['verdict'] == 'TRADING_DAY_SETTLED_PASS'
    assert r_pass['live_trading_verified'] is True
    assert r_pass['nav_settlement']['phase'] == 'fully_settled'
    assert r_pass['issues'] == []
