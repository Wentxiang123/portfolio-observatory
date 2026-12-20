"""Targeted regression tests for:
Bug 1: Closed-market false orange warnings & cache-time-as-quote-time bug (Sunday 00:45 BJ GOOGL/BRK-B/GLD/510580.SS).
Includes first-round review hardening:
- Rejects 14:50 feed drops, unfinished 14:55 candles (fetched before close), and future quote timestamps.
- Preserves real failures for Saturday early-morning BJ US trading, 24/7 crypto, truly expired/missing quotes,
  and incomplete lunch-break quotes.
- Weekend/holiday cold restart NEVER wipes same-day PnL on days with active trading (e.g. Saturday 00:00-05:00 BJ US),
  NEVER borrows future closes for historical dates, and marks unvalued when no reliable same-day baseline exists.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app import fx as fx_mod, pnl_calendar, portfolio_live, portfolio_subportfolio as subp
from app.db import Session
from app.pnl_calendar import BJ_TZ


def _seed_fx_days(days: list[date], cny: str = '7.00'):
    with Session.begin() as s:
        for d in days:
            ts = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
            fx_mod.save_historical_fx_day(s, d, {
                'date': d.isoformat(),
                'fx_as_of_date': d.isoformat(),
                'base': 'USD',
                'rates': {'USD': '1', 'USDT': '1', 'CNY': cny},
                'source': 'TestFX',
                'as_of': ts.isoformat(),
                'fetched_at': ts.isoformat(),
                'is_estimated': False,
                'estimated_currencies': [],
            })


def _add_holdings(client, items: list[dict]):
    r = client.post('/api/manual-holdings/batch', json={'request_id': str(uuid4()), 'items': items})
    assert r.status_code == 200, r.text


def test_bug1_sunday_0045_closed_markets_no_false_orange_warning_and_no_unnecessary_fetches(client, monkeypatch):
    """Exact production scenario: Sunday 2026-12-20 00:45 BJ with GOOGL, BRK-B, GLD, 510580.SS & 007028:
    - After obtaining Friday's completed closing bars, subsequent scheduled ticks skip unnecessary requests
      and produce ZERO orange stale_warnings (in both full portfolio AND sub-portfolio).
    - Even a manual refresh (`force_live=True`) that hits a Yahoo failure/timeout while closed reuses the
      verified recent close cleanly with ZERO false degraded warnings!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d18 = date(2026, 12, 18)  # Friday
    d19 = date(2026, 12, 19)  # Saturday
    d20 = date(2026, 12, 20)  # Sunday
    _seed_fx_days([d18, d19, d20], cny='7.00')

    _add_holdings(client, [
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'GOOGL',
            'value': '1800', 'quantity': '10', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'GOOGL', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
            'value': '450', 'quantity': '1', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'BRK-B', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'GLD',
            'value': '250', 'quantity': '1', 'asset_type': 'etf',
            'market': 'US', 'market_symbol': 'GLD', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '510580',
            'value': '1000', 'quantity': '1000', 'asset_type': 'etf',
            'market': 'CN_SH', 'market_symbol': '510580.SS', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '007028',
            'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007028', 'as_of': '2026-12-18T15:00:00+08:00',
        },
    ])

    t_sun = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun)

    yahoo_calls = {'n': 0}
    fund_calls = {'n': 0}
    fail_mode = {'fail': False}

    def _fake_yahoo(sym, range_str='10d'):
        yahoo_calls['n'] += 1
        if fail_mode['fail']:
            raise RuntimeError(f'Simulated Sunday Yahoo failure for {sym}')
        if sym == '510580.SS':
            # Completed Friday 14:55 BJ A-share closing bar
            return ([(datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.000'))], Decimal('1.000'))
        # Completed Friday 15:55 EST (= Saturday 04:55-04:59:59 BJ) US closing bar
        px = {'GOOGL': Decimal('180'), 'BRK-B': Decimal('450'), 'GLD': Decimal('250')}[sym]
        return ([(datetime(2026, 12, 19, 4, 59, 59, tzinfo=BJ_TZ), px)], px)

    def _fake_fund(code):
        fund_calls['n'] += 1
        if fail_mode['fail']:
            raise RuntimeError(f'Simulated Sunday Eastmoney failure for {code}')
        return [(d18, Decimal('1.0000'))]

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _fake_yahoo)
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', _fake_fund)

    # Tick 1 (00:45): cold cache fetches once cleanly
    with Session.begin() as s:
        doc1 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        v1 = portfolio_live._convert_stored_live_doc(doc1, 'CNY')
    assert v1['status'] != 'degraded'
    assert v1['data_quality']['stale_warnings'] == []
    assert yahoo_calls['n'] == 4  # GOOGL, BRK-B, GLD, 510580.SS (exact once each)
    assert fund_calls['n'] == 1

    # Tick 2 (00:46, scheduled tick `force_live=False`): MUST skip all unnecessary network calls!
    t_sun2 = datetime(2026, 12, 20, 0, 46, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun2)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun2)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun2)
    fail_mode['fail'] = True
    with Session.begin() as s:
        doc2 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        v2 = portfolio_live._convert_stored_live_doc(doc2, 'CNY')
    assert yahoo_calls['n'] == 4  # ZERO extra Yahoo requests while closed with verified close!
    assert fund_calls['n'] == 1   # ZERO extra Eastmoney requests!
    assert v2['status'] != 'degraded'
    assert v2['data_quality']['stale_warnings'] == []
    assert v2['is_complete_portfolio'] is True

    # Tick 3 (00:47, manual refresh `force_live=True` while Yahoo fails): STILL zero false orange warning!
    t_sun3 = datetime(2026, 12, 20, 0, 47, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun3)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun3)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun3)
    v3 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert v3['status'] != 'degraded'
    assert v3['data_quality']['stale_warnings'] == []
    assert v3['is_complete_portfolio'] is True

    # Sub-portfolio of GOOGL + 510580.SS ALSO has zero stale warnings & real quote time (NOT 00:45/00:47!)
    by_sym = {a['symbol']: a['asset_key'] for a in v3['available_assets']}
    sub = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['GOOGL']), ('asset_keys', by_sym['510580']), ('display_currency', 'CNY')],
    ).json()
    assert sub['status'] != 'degraded'
    assert sub['data_quality']['stale_warnings'] == []
    assert sub['data_quality']['latest_quote_at'].startswith('2026-12-19T04:59:59')


def test_bug1_strict_close_bar_rejects_1450_drop_1455_unfinished_and_future_timestamp(client, monkeypatch):
    """First-round review edge cases:
    - 14:50 feed drop (10m before 15:00 close) MUST NOT be treated as completed close!
    - 14:55 candle fetched at 14:57 (before 15:00 close) MUST NOT be treated as completed close!
    - Future quote timestamp MUST be rejected!
    - When a truly stale quote falls back during failure, warning MUST display REAL quote time (NOT cache write time!).
    """
    portfolio_live._clear_shared_quote_cache()
    cn_close_utc = datetime(2026, 12, 18, 15, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    sun_now_utc = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)

    # 1. 14:50 feed drop fetched at 15:05 -> REJECTED!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 14, 50, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 15, 5, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        cn_close_utc,
        sun_now_utc,
    ) is False

    # 2. 14:55 unfinished bar fetched at 14:57 (before 15:00 close!) -> REJECTED!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 14, 55, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 14, 57, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        cn_close_utc,
        sun_now_utc,
    ) is False

    # 3. Future timestamp (beyond close / clock) -> REJECTED!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 20, 1, 10, 0, tzinfo=BJ_TZ),
        sun_now_utc,
        cn_close_utc,
        sun_now_utc,
    ) is False
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 15, 20, 0, tzinfo=BJ_TZ),
        sun_now_utc,
        cn_close_utc,
        sun_now_utc,
    ) is False

    # 4. Completed 14:55 / 14:59:59 bar fetched at 15:01 -> ACCEPTED!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 14, 55, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 15, 1, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        cn_close_utc,
        sun_now_utc,
    ) is True

    # 5. End-to-end: 14:50 feed drop cached at Sunday 00:45 -> MUST NOT skip fetch on 00:46,
    #    and when fetch fails, warning MUST display real quote time `12-18 14:50`, NOT cache write time `00:45`!
    d18 = date(2026, 12, 18)
    d20 = date(2026, 12, 20)
    _seed_fx_days([d18, d20], cny='7.00')
    _add_holdings(client, [{
        'account_id': None, 'currency': 'CNY', 'symbol': '510580',
        'value': '1000', 'quantity': '1000', 'asset_type': 'etf',
        'market': 'CN_SH', 'market_symbol': '510580.SS', 'as_of': '2026-12-18T15:00:00+08:00',
    }])
    t0 = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t0)
    monkeypatch.setattr(fx_mod, 'now', lambda: t0)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t0)
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([(datetime(2026, 12, 18, 14, 50, 0, tzinfo=BJ_TZ), Decimal('1.000'))], Decimal('1.000')),
    )
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)

    # Next minute 00:46: Yahoo fails -> MUST attempt fetch (NOT skip!) and print real quote time `12-18 14:50`, NOT `00:45`!
    t1 = datetime(2026, 12, 20, 0, 46, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t1)
    monkeypatch.setattr(fx_mod, 'now', lambda: t1)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t1)
    calls_after = {'n': 0}

    def _fail_yahoo(sym, range_str='10d'):
        calls_after['n'] += 1
        raise RuntimeError('Network down')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _fail_yahoo)
    with Session.begin() as s:
        doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        view = portfolio_live._convert_stored_live_doc(doc, 'CNY')
    assert calls_after['n'] == 1
    warns = view['data_quality']['stale_warnings']
    assert any('510580.SS' in w and '12-18 14:50' in w and '00:45' not in w for w in warns), warns


def test_bug1_saturday_early_morning_us_open_crypto_247_and_lunch_break(client, monkeypatch):
    """Verify:
    1. Saturday 02:00 BJ: US market IS OPEN (Friday 13:00 EST) -> Yahoo failure MUST NOT be masked!
    2. Sunday 00:45 BJ: Crypto OKX 24/7 -> OKX failure MUST NEVER be masked!
    3. Friday 12:15 BJ CN lunch break: completed 11:25 bar fetched at 11:31 skips redundant fetch,
       while stale 10:15 bar still fetches & reports failure!
    """
    portfolio_live._clear_shared_quote_cache()

    # 1. Saturday 02:00 BJ -> US XNYS is OPEN!
    t_sat_0200 = datetime(2026, 12, 19, 2, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    us_sess = portfolio_live._exchange_market_session_info('US', t_sat_0200)
    assert us_sess['is_open'] is True
    with portfolio_live._QUOTE_CACHE_LOCK:
        portfolio_live._LAST_TRUSTED_QUOTES[('yahoo', 'GOOGL')] = (
            t_sat_0200 - timedelta(minutes=2),
            datetime(2026, 12, 19, 1, 55, 0, tzinfo=BJ_TZ),
            ([(datetime(2026, 12, 19, 1, 55, 0, tzinfo=BJ_TZ), Decimal('185'))], Decimal('180')),
        )
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sat_0200)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (_ for _ in ()).throw(RuntimeError('Live US outage')))
    _, _, _, stale_us, fb_us = portfolio_live._prefetch_quotes_parallel(
        yahoo_syms={'GOOGL'}, fund_codes=set(), okx_insts=set(),
        target_day=date(2026, 12, 19), force_live=False, yahoo_markets={'GOOGL': 'US'},
    )
    assert 'GOOGL' in fb_us
    assert any('GOOGL' in w and '01:55' in w for w in stale_us), stale_us

    # 2. Sunday 00:45 BJ -> Crypto OKX 24/7 failure MUST NEVER be masked!
    t_sun = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun)
    with portfolio_live._QUOTE_CACHE_LOCK:
        portfolio_live._LAST_TRUSTED_QUOTES[('okx', 'BTC-USDT:2026-12-20')] = (
            t_sun - timedelta(minutes=2),
            datetime(2026, 12, 20, 0, 42, 0, tzinfo=BJ_TZ),
            [(datetime(2026, 12, 20, 0, 42, 0, tzinfo=BJ_TZ), Decimal('100000'))],
        )
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', lambda inst, d: (_ for _ in ()).throw(RuntimeError('OKX outage')))
    _, _, _, stale_cr, fb_cr = portfolio_live._prefetch_quotes_parallel(
        yahoo_syms=set(), fund_codes=set(), okx_insts={'BTC-USDT'},
        target_day=date(2026, 12, 20), force_live=False,
    )
    assert 'BTC-USDT' in fb_cr
    assert any('BTC-USDT' in w and '00:42' in w for w in stale_cr), stale_cr

    # 3. Friday 12:15 BJ CN lunch break:
    #    - 510580.SS has completed 11:25 morning close fetched at 11:31 -> skipped with 0 warnings!
    #    - 512890.SS has stale 10:15 bar -> NOT skipped, reports real 10:15 failure!
    portfolio_live._clear_shared_quote_cache()
    t_lunch = datetime(2026, 12, 18, 12, 15, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_lunch)
    with portfolio_live._QUOTE_CACHE_LOCK:
        portfolio_live._LAST_TRUSTED_QUOTES[('yahoo', '510580.SS')] = (
            datetime(2026, 12, 18, 11, 31, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
            datetime(2026, 12, 18, 11, 25, 0, tzinfo=BJ_TZ),
            ([(datetime(2026, 12, 18, 11, 25, 0, tzinfo=BJ_TZ), Decimal('1.01'))], Decimal('1.00')),
        )
        portfolio_live._LAST_TRUSTED_QUOTES[('yahoo', '512890.SS')] = (
            datetime(2026, 12, 18, 11, 31, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
            datetime(2026, 12, 18, 10, 15, 0, tzinfo=BJ_TZ),
            ([(datetime(2026, 12, 18, 10, 15, 0, tzinfo=BJ_TZ), Decimal('1.01'))], Decimal('1.00')),
        )
    lunch_called = []

    def _lunch_fail(sym, range_str='10d'):
        lunch_called.append(sym)
        raise RuntimeError('Lunch outage')

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _lunch_fail)
    _, _, _, stale_lunch, fb_lunch = portfolio_live._prefetch_quotes_parallel(
        yahoo_syms={'510580.SS', '512890.SS'}, fund_codes=set(), okx_insts=set(),
        target_day=date(2026, 12, 18), force_live=False,
        yahoo_markets={'510580.SS': 'CN_SH', '512890.SS': 'CN_SH'},
    )
    assert lunch_called == ['512890.SS']  # 510580.SS skipped; 512890.SS fetched!
    assert '510580.SS' not in fb_lunch and '512890.SS' in fb_lunch
    assert any('512890.SS' in w and '10:15' in w for w in stale_lunch)


def test_bug1_weekend_cold_restart_saturday_anti_pnl_wipe_and_historical_no_future_close(client, monkeypatch):
    """First-round review counterexamples:
    1. Saturday 08:00 BJ cold restart (after US traded 00:00-05:00 BJ on Saturday!):
       - If Saturday's same-day persisted snapshot exists (ref=180, end=190, pnl=+100 USD), restores REAL +100 USD PnL (NEVER wipes to 0!).
       - If ONLY Friday's persisted doc exists (no Saturday snapshot), refuses to carry-zero and marks GOOGL honestly `unvalued`!
    2. Sunday 00:45 BJ cold restart (0 US trading minutes on Sunday):
       - Safely carries Saturday's verified Friday close (open=close=190, pnl=0) with ZERO false warnings!
    3. Historical Friday (2026-12-18) sampled on Sunday (2026-12-20):
       - NEVER borrows Saturday's future close!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)  # Friday
    d19 = date(2026, 12, 19)  # Saturday (US traded 00:00-05:00 BJ!)
    d20 = date(2026, 12, 20)  # Sunday (0 US trading minutes)
    _seed_fx_days([d17, d18, d19, d20], cny='7.00')

    _add_holdings(client, [{
        'account_id': None, 'currency': 'USD', 'symbol': 'GOOGL',
        'value': '1800', 'quantity': '10', 'asset_type': 'stock',
        'market': 'US', 'market_symbol': 'GOOGL', 'as_of': '2026-12-17T15:00:00+08:00',
    }])

    # Case 1A: Sample Saturday 05:05 BJ normally (ref=180 at Fri 23:55 BJ -> close=190 at Sat 04:59:59 BJ => +100 USD = +700 CNY!)
    t_sat_0505 = datetime(2026, 12, 19, 5, 5, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sat_0505)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sat_0505)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sat_0505)
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([
            (datetime(2026, 12, 18, 23, 55, 0, tzinfo=BJ_TZ), Decimal('180')),
            (datetime(2026, 12, 19, 2, 0, 0, tzinfo=BJ_TZ), Decimal('186')),
            (datetime(2026, 12, 19, 4, 59, 59, tzinfo=BJ_TZ), Decimal('190')),
        ], Decimal('180')),
    )
    with Session.begin() as s:
        doc_sat = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d19, force_live=True, allow_network=True)
        v_sat = portfolio_live._convert_stored_live_doc(doc_sat, 'CNY')
    assert Decimal(v_sat['net_pnl']) == Decimal('700')

    # Cold restart at Saturday 08:00 BJ with Yahoo DOWN: MUST preserve Saturday's REAL +700 CNY PnL (NEVER zero it!)
    portfolio_live._clear_shared_quote_cache()
    t_sat_0800 = datetime(2026, 12, 19, 8, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sat_0800)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sat_0800)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sat_0800)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (_ for _ in ()).throw(RuntimeError('Yahoo down')))
    with Session.begin() as s:
        doc_sat_restart = portfolio_live.sample_and_persist_live_day(
            s, 'legacy', target_day=d19, force_live=True, allow_network=True, reset_opening_baseline=True
        )
        v_sat_restart = portfolio_live._convert_stored_live_doc(doc_sat_restart, 'CNY')
    assert v_sat_restart['is_complete_portfolio'] is True
    assert Decimal(v_sat_restart['net_pnl']) == Decimal('700')  # Real Saturday PnL preserved!
    assert v_sat_restart['data_quality']['stale_warnings'] == []

    # Case 2: Cold restart at Sunday 00:45 BJ with Yahoo DOWN (0 US trading minutes on Sunday):
    # Safely carries Saturday's verified Friday close (190 * 10 * 7 = 13300 CNY, pnl = 0, 0 false warnings!)
    portfolio_live._clear_shared_quote_cache()
    t_sun_0045 = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun_0045)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun_0045)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun_0045)
    with Session.begin() as s:
        doc_sun = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        v_sun = portfolio_live._convert_stored_live_doc(doc_sun, 'CNY')
    assert v_sun['is_complete_portfolio'] is True
    assert Decimal(v_sun['total_assets']) == Decimal('13300')
    assert Decimal(v_sun['net_pnl']) == Decimal('0')
    assert v_sun['data_quality']['stale_warnings'] == []

    # Case 3: Historical Friday (2026-12-18) sampled on Sunday (2026-12-20) with Yahoo DOWN:
    # MUST NOT borrow Saturday's future close (190)! Since Friday has no saved snapshot -> honestly unvalued!
    portfolio_live._clear_shared_quote_cache()
    with Session.begin() as s:
        doc_fri = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=False, allow_network=True)
        v_fri = portfolio_live._convert_stored_live_doc(doc_fri, 'CNY')
    assert v_fri['is_complete_portfolio'] is False
    assert v_fri['coverage']['unvalued_count'] == 1
    assert v_fri['coverage']['unvalued_items'][0]['symbol'] == 'GOOGL'

    # Case 1B: Remove Saturday's persisted `livepnl_assets` doc so ONLY Friday (empty) exists, then cold-restart Saturday 08:00 BJ:
    # Because Saturday HAD trading minutes (00:00-05:00 BJ), MUST NOT zero PnL -> honestly unvalued!
    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sat_0800)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sat_0800)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sat_0800)
    with Session.begin() as s:
        row = s.get(portfolio_live.Setting, subp.sub_assets_setting_key('legacy', d19.isoformat()))
        if row is not None:
            s.delete(row)
    with Session.begin() as s:
        doc_sat_miss = portfolio_live.sample_and_persist_live_day(
            s, 'legacy', target_day=d19, force_live=True, allow_network=True, reset_opening_baseline=True
        )
        v_sat_miss = portfolio_live._convert_stored_live_doc(doc_sat_miss, 'CNY')
    assert v_sat_miss['is_complete_portfolio'] is False
    assert v_sat_miss['coverage']['unvalued_count'] == 1


def test_bug1_real_yahoo_provider_timestamp_clamping_second_sample_no_http_and_legacy_cache_compat(client, monkeypatch):
    """Real provider timestamp path (mocking ONLY `_http_get_json` with real Yahoo v8 chart JSON!):
    1. US 16:00:00 ET close (= Sat 05:00:00 BJ) is clamped to exact 05:00:00 BJ (NOT 05:04:59.999999!),
       after-hours 16:15 ET bar & 16:20 ET regularMarketTime are dropped, and 2nd Sunday sample makes ZERO HTTP calls!
    2. US half-day (2026-12-24 13:00 ET = Fri 02:00 BJ) clamps 13:00 ET to exact 02:00 BJ and drops 13:15 ET after-hours!
    3. A-share lunch (11:30 BJ) & close (15:00 BJ) clamp cleanly without +5m overshoot and drop 12:00 / 15:10 out-of-session bars!
    4. Exact legacy persisted artifact `05:04:59.999999` is accepted & normalized on weekend restart, while arbitrary
       after-hours timestamps (`05:02:00`, `05:04:00`, `05:04:59.000000`, `05:05:00`, `05:15:00`) are ALL strictly rejected!
    """
    from zoneinfo import ZoneInfo
    ny_tz = ZoneInfo('America/New_York')
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    # --- 1. Real `fetch_yahoo_intraday` on US normal close + half-day + A-share lunch/close ---
    t_sun_0045 = datetime(2026, 12, 20, 0, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun_0045)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun_0045)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun_0045)

    us_1555 = int(datetime(2026, 12, 18, 15, 55, 0, tzinfo=ny_tz).timestamp())
    us_1600 = int(datetime(2026, 12, 18, 16, 0, 0, tzinfo=ny_tz).timestamp())
    us_1600_02 = int(datetime(2026, 12, 18, 16, 0, 2, tzinfo=ny_tz).timestamp())
    us_1615_ah = int(datetime(2026, 12, 18, 16, 15, 0, tzinfo=ny_tz).timestamp())

    cn_1125 = int(datetime(2026, 12, 18, 11, 25, 0, tzinfo=BJ_TZ).timestamp())
    cn_1130 = int(datetime(2026, 12, 18, 11, 30, 0, tzinfo=BJ_TZ).timestamp())
    cn_1200_lunch = int(datetime(2026, 12, 18, 12, 0, 0, tzinfo=BJ_TZ).timestamp())
    cn_1455 = int(datetime(2026, 12, 18, 14, 55, 0, tzinfo=BJ_TZ).timestamp())
    cn_1500 = int(datetime(2026, 12, 18, 15, 0, 0, tzinfo=BJ_TZ).timestamp())
    cn_1510_ah = int(datetime(2026, 12, 18, 15, 10, 0, tzinfo=BJ_TZ).timestamp())

    http_calls: list[str] = []

    def _fake_http_get_json(url: str, timeout: float = 10):
        http_calls.append(url)
        if '510580.SS' in url:
            return {
                'chart': {
                    'result': [{
                        'meta': {
                            'symbol': '510580.SS',
                            'exchangeTimezoneName': 'Asia/Shanghai',
                            'chartPreviousClose': 1.00,
                            'regularMarketPrice': 1.02,
                            'regularMarketTime': cn_1500,
                        },
                        'timestamp': [cn_1125, cn_1130, cn_1200_lunch, cn_1455, cn_1500, cn_1510_ah],
                        'indicators': {'quote': [{'close': [1.005, 1.006, 9.99, 1.019, 1.02, 8.88]}]},
                    }]
                }
            }
        return {
            'chart': {
                'result': [{
                    'meta': {
                        'symbol': 'GOOGL',
                        'exchangeTimezoneName': 'America/New_York',
                        'chartPreviousClose': 180.0,
                        'regularMarketPrice': 185.0,
                        'regularMarketTime': us_1600_02,
                    },
                    'timestamp': [us_1555, us_1600, us_1615_ah],
                    'indicators': {'quote': [{'close': [184.5, 185.0, 199.99]}]},
                }]
            }
        }

    monkeypatch.setattr(pnl_calendar, '_http_get_json', _fake_http_get_json)

    # Verify US direct parse: 16:00 ET -> exact Sat 05:00:00 BJ (NOT 05:04:59.999999!), 16:15 AH dropped!
    us_bars, _ = pnl_calendar.fetch_yahoo_intraday('GOOGL', range_str='5d')
    assert [dt.isoformat() for dt, _ in us_bars] == [
        '2026-12-19T04:59:59.999999+08:00',
        '2026-12-19T05:00:00+08:00',
    ]
    assert us_bars[-1][1] == Decimal('185.0')

    # Verify A-share direct parse: 11:30 & 15:00 clamped cleanly, 12:00 lunch & 15:10 AH dropped!
    cn_bars, _ = pnl_calendar.fetch_yahoo_intraday('510580.SS', range_str='5d')
    assert [dt.isoformat() for dt, _ in cn_bars] == [
        '2026-12-18T11:29:59.999999+08:00',
        '2026-12-18T11:30:00+08:00',
        '2026-12-18T14:59:59.999999+08:00',
        '2026-12-18T15:00:00+08:00',
    ]
    assert cn_bars[-1][1] == Decimal('1.02')

    # Verify US half-day (2026-12-24 Christmas Eve 13:00 ET = Fri 02:00 BJ): 13:00 ET exact, 13:15 ET AH dropped!
    t_xmas = datetime(2026, 12, 25, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_xmas)
    hd_1255 = int(datetime(2026, 12, 24, 12, 55, 0, tzinfo=ny_tz).timestamp())
    hd_1300 = int(datetime(2026, 12, 24, 13, 0, 0, tzinfo=ny_tz).timestamp())
    hd_1315_ah = int(datetime(2026, 12, 24, 13, 15, 0, tzinfo=ny_tz).timestamp())
    monkeypatch.setattr(
        pnl_calendar, '_http_get_json',
        lambda url, timeout=10: {
            'chart': {
                'result': [{
                    'meta': {
                        'symbol': 'GOOGL',
                        'exchangeTimezoneName': 'America/New_York',
                        'chartPreviousClose': 185.0,
                        'regularMarketPrice': 199.0,
                        'regularMarketTime': hd_1315_ah,  # After-hours 13:15 ET on half-day MUST be ignored!
                    },
                    'timestamp': [hd_1255, hd_1300, hd_1315_ah],
                    'indicators': {'quote': [{'close': [186.0, 186.5, 199.0]}]},
                }]
            }
        },
    )
    hd_bars, _ = pnl_calendar.fetch_yahoo_intraday('GOOGL', range_str='5d')
    assert [dt.isoformat() for dt, _ in hd_bars] == [
        '2026-12-25T01:59:59.999999+08:00',
        '2026-12-25T02:00:00+08:00',
    ]
    assert hd_bars[-1][1] == Decimal('186.5')  # 199.0 after-hours price NOT mixed in!

    # --- 2. End-to-end real provider path on Sunday 00:45 -> 00:46: 2nd sample sends ZERO HTTP requests! ---
    portfolio_live._clear_shared_quote_cache()
    http_calls.clear()
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun_0045)
    monkeypatch.setattr(pnl_calendar, '_http_get_json', _fake_http_get_json)

    d18 = date(2026, 12, 18)
    d19 = date(2026, 12, 19)
    d20 = date(2026, 12, 20)
    _seed_fx_days([d18, d19, d20], cny='7.00')
    _add_holdings(client, [
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'GOOGL',
            'value': '1850', 'quantity': '10', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'GOOGL', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '510580',
            'value': '1020', 'quantity': '1000', 'asset_type': 'etf',
            'market': 'CN_SH', 'market_symbol': '510580.SS', 'as_of': '2026-12-18T15:00:00+08:00',
        },
    ])
    with Session.begin() as s:
        doc1 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        v1 = portfolio_live._convert_stored_live_doc(doc1, 'CNY')
    assert len(http_calls) == 2
    assert v1['data_quality']['latest_quote_at'] == '2026-12-19T05:00:00+08:00'
    assert v1['data_quality']['stale_warnings'] == []

    # 2nd scheduled tick at 00:46 BJ: ZERO HTTP requests!
    t_sun_0046 = datetime(2026, 12, 20, 0, 46, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_sun_0046)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_sun_0046)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_sun_0046)
    with Session.begin() as s:
        doc2 = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d20, force_live=False, allow_network=True)
        v2 = portfolio_live._convert_stored_live_doc(doc2, 'CNY')
    assert len(http_calls) == 2  # ZERO additional HTTP requests!
    assert v2['data_quality']['stale_warnings'] == []

    # --- 3. Legacy cache artifact `05:04:59.999999` accepted, arbitrary after-hours strictly rejected! ---
    us_close_utc = datetime(2026, 12, 19, 5, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    fetched_post = datetime(2026, 12, 19, 5, 5, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    # Exact legacy artifact from old line 578 -> ACCEPTED!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 19, 5, 4, 59, 999999, tzinfo=BJ_TZ), fetched_post, us_close_utc, t_sun_0046
    ) is True
    # Arbitrary after-hours timestamps -> ALL REJECTED!
    for bad_dt in [
        datetime(2026, 12, 19, 5, 2, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 19, 5, 3, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 19, 5, 4, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 19, 5, 4, 59, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 19, 5, 5, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 19, 5, 15, 0, tzinfo=BJ_TZ),
    ]:
        assert portfolio_live._is_completed_session_close_quote(
            bad_dt, fetched_post, us_close_utc, t_sun_0046
        ) is False, f'After-hours timestamp {bad_dt} MUST be rejected!'

