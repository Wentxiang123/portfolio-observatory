"""Isolated regression tests for Portfolio Live PnL Chart P2 (Multi-select mixed-holding sub-portfolio).

Covers:
1. Mixed-asset selection (US ETF + CN feeder fund + pure bond + crypto) deduplicated by stable `asset_key`:
   - Real per-asset curves & values (strictly NOT weight-splitting total curve, NO unchosen cash mixed in).
   - Pure bond / daily-NAV-only selection has zero fabricated intraday ripples.
   - Display-currency switching preserves exact asset set with strictly future-free historical point-in-time FX.
   - Zero network calls on GET; zero mutation/pollution of full portfolio or PnL calendar.
2. Counterexample regression: intraday trade between two K-bars (10:01 buy 100 USD, 10:02 USD/CNY 7.0 -> 7.1,
   10:05 bar still 100 USD) locks capital flow at exact trade time (10:01 @ 7.00 = 700 CNY), producing
   +10 CNY contribution (NOT 0!) and never counting buy/sell principal as profit.
3. Incomplete data honesty: unvalued asset -> `partial` / `unavailable`; missing FX -> NEVER falls back to 1.0;
   selected-subset active-session gap segmentation (true CN gap breaks CN selection without breaking pure bond/US).
4. Holding invalidation warning on removed/sold holdings, duplicate key dedupe, empty selection, and owner isolation.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app import fx as fx_mod, pnl_calendar, portfolio_live, portfolio_subportfolio as subp
from app.db import Session, Setting, request_owner
from app.pnl_calendar import BJ_TZ
from app.research_profiles import owner_fingerprint


def _seed_fx(
    day_open: date,
    day_close: date,
    rates_open: dict[str, str],
    rates_close: dict[str, str],
    *,
    close_as_of_bj: datetime | None = None,
):
    open_ts = datetime(day_open.year, day_open.month, day_open.day, 16, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    close_ts = (
        close_as_of_bj.astimezone(timezone.utc)
        if close_as_of_bj is not None
        else datetime(day_close.year, day_close.month, day_close.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    )
    with Session.begin() as s:
        fx_mod.save_historical_fx_day(s, day_open, {
            'date': day_open.isoformat(),
            'fx_as_of_date': day_open.isoformat(),
            'base': 'USD',
            'rates': rates_open,
            'source': 'TestFX',
            'as_of': open_ts.isoformat(),
            'fetched_at': open_ts.isoformat(),
            'is_estimated': False,
            'estimated_currencies': [],
        })
        fx_mod.save_historical_fx_day(s, day_close, {
            'date': day_close.isoformat(),
            'fx_as_of_date': day_close.isoformat(),
            'base': 'USD',
            'rates': rates_close,
            'source': 'TestFX',
            'as_of': close_ts.isoformat(),
            'fetched_at': close_ts.isoformat(),
            'is_estimated': False,
            'estimated_currencies': [],
        })


def _add_holdings(client, items: list[dict]):
    r = client.post('/api/manual-holdings/batch', json={'request_id': str(uuid4()), 'items': items})
    assert r.status_code == 200, r.text


def _set_cash(client, currency: str, amount: str):
    r = client.put('/api/portfolio/cash', json={'currency': currency, 'amount': amount, 'expected': None})
    assert r.status_code == 200, r.text


def test_p2_mixed_subportfolio_real_per_asset_curves_no_weight_splitting_and_no_cash(client, monkeypatch):
    """Mixed portfolio (US ETF + CN feeder + pure bond + crypto + large cash):
    - Sub-portfolio aggregates real per-asset curves with ZERO cash mixed in and NO weight-splitting.
    - Pure bond selection produces zero fabricated intraday movement.
    - Display-currency switching & GET subportfolio make 0 network calls and do not pollute full portfolio/calendar.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    fixed_now = datetime(2026, 12, 18, 14, 30, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(portfolio_live, 'now', lambda: fixed_now)

    # FX shifts at 12:00 BJ: USD/CNY 7.00 -> 7.10 (strictly future-free before 12:00!)
    _seed_fx(
        d17, d18,
        {'USD': '1', 'USDT': '1', 'CNY': '7.00'},
        {'USD': '1', 'USDT': '1', 'CNY': '7.10'},
        close_as_of_bj=datetime(2026, 12, 18, 12, 0, 0, tzinfo=BJ_TZ),
    )

    _add_holdings(client, [
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'QQQM',
            'value': '1000', 'quantity': '5', 'asset_type': 'etf',
            'market': 'US', 'market_symbol': 'QQQM', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '021550',
            'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '021550', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '007169',
            'value': '2000', 'quantity': '2000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007169', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'USDT', 'symbol': 'BTC',
            'value': '1000', 'quantity': '0.01', 'asset_type': 'crypto',
            'market': 'CRYPTO', 'market_symbol': 'BTC', 'as_of': '2026-12-17T15:00:00+08:00',
        },
    ])
    # Huge unchosen cash balances that MUST NEVER leak into sub-portfolio!
    _set_cash(client, 'CNY', '50000')
    _set_cash(client, 'USD', '10000')

    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (fixed_now, {'dividends': {}, 'splits': {}})
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: [(d17, Decimal('1.0000'))],
    )

    def _fake_yahoo(sym, range_str='10d'):
        if sym == '159307.SZ':
            # Moves -2% -> feeder 0.95 * -2% = -1.9% -> -19 CNY on 1000 shares
            return ([
                (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.000')),
                (datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ), Decimal('0.990')),
                (datetime(2026, 12, 18, 14, 0, 0, tzinfo=BJ_TZ), Decimal('0.980')),
            ], Decimal('1.000'))
        # QQQM: US session early morning BJ 02:00 moves +10 USD/share -> +50 USD on 5 shares
        return ([
            (datetime(2026, 12, 17, 16, 0, 0, tzinfo=BJ_TZ), Decimal('200')),
            (datetime(2026, 12, 18, 2, 0, 0, tzinfo=BJ_TZ), Decimal('210')),
        ], Decimal('200'))

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _fake_yahoo)
    monkeypatch.setattr(
        pnl_calendar, 'fetch_okx_intraday_for_day',
        lambda inst, day: [
            (datetime(2026, 12, 17, 23, 55, 0, tzinfo=BJ_TZ), Decimal('100000')),
            (datetime(2026, 12, 18, 11, 0, 0, tzinfo=BJ_TZ), Decimal('102000')),  # +20 USDT on 0.01 BTC
            (datetime(2026, 12, 18, 14, 0, 0, tzinfo=BJ_TZ), Decimal('105000')),  # +50 USDT on 0.01 BTC
        ],
    )
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', lambda inst: None)

    full_before = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert full_before['owner_fingerprint'] == owner_fingerprint('legacy')
    avail = full_before['available_assets']
    avail_by_sym = {a['symbol']: a for a in avail}
    assert set(avail_by_sym.keys()) == {'QQQM', '021550', '007169', 'BTC'}
    # Cash is NEVER in selectable holdings
    assert all(a['asset_type'] != 'cash' for a in avail)

    # Forbid ALL network calls for read-only sub-portfolio queries!
    def _boom(*args, **kwargs):
        raise AssertionError('Subportfolio GET MUST NOT make network calls!')

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_daily_closes', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', _boom)

    k_fund = avail_by_sym['021550']['asset_key']
    k_btc = avail_by_sym['BTC']['asset_key']
    k_bond = avail_by_sym['007169']['asset_key']
    k_qqqm = avail_by_sym['QQQM']['asset_key']

    # 1. Select {021550 (CNY), BTC (USDT)} in CNY:
    #    - 021550: open=1000 CNY, close=981 CNY, pnl=-19 CNY (0 FX)
    #    - BTC: open=1000 USDT * 7.00 = 7000 CNY, close=1050 USDT * 7.10 = 7455 CNY
    #      price_pnl = 50 * 7.10 = 355 CNY, fx_pnl = 100 CNY, total_pnl = 455 CNY
    #    - Combined: total_mv = 981 + 7455 = 8436 CNY (NO 50000 CNY / 10000 USD cash mixed in!)
    #      net_pnl = -19 + 455 = +436 CNY; breakdown: cn_fund=-19, crypto=+355, equity=0, fx=+100!
    r_sub = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_fund), ('asset_keys', k_btc), ('display_currency', 'CNY')],
    )
    assert r_sub.status_code == 200, r_sub.text
    sub = r_sub.json()
    assert sub['is_complete_selection'] is True
    assert sub['scope']['includes_cash'] is False
    assert sub['scope']['weight_split'] is False
    assert Decimal(sub['total_market_value']) == Decimal('8436')
    assert Decimal(sub['net_pnl']) == Decimal('436')
    assert Decimal(sub['breakdown']['cn_fund']) == Decimal('-19')
    assert Decimal(sub['breakdown']['crypto']) == Decimal('355')
    assert Decimal(sub['breakdown']['equity']) == Decimal('0')
    assert Decimal(sub['breakdown']['fx']) == Decimal('100')
    # Prove NO proportional weight-splitting from QQQM (02:00 bar of QQQM is NOT in {021550, BTC} timestamps!)
    sub_times = [p['t'] for p in sub['points']]
    assert '02:00' not in sub_times
    assert '10:00' in sub_times and '11:00' in sub_times and '14:00' in sub_times
    # Strictly future-free FX: 10:00 & 11:00 bars (before 12:00 FX shift) MUST use fx_open 7.00, NOT 7.10!
    pt_1100 = next(p for p in sub['points'] if p['t'] == '11:00')
    # At 11:00: 021550=-9.5 CNY, BTC=+20 USDT * 7.00 = +140 CNY -> net_pnl = +130.5 CNY, fx = 0!
    assert Decimal(pt_1100['net_pnl']) == Decimal('130.5')
    assert Decimal(pt_1100['fx']) == Decimal('0')

    # 2. Switch display_currency to USD on the EXACT same selection:
    r_sub_usd = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_fund), ('asset_keys', k_btc), ('display_currency', 'USD')],
    )
    assert r_sub_usd.status_code == 200
    sub_usd = r_sub_usd.json()
    assert sub_usd['selected_keys'] == [k_fund, k_btc]
    assert sub_usd['display_currency'] == 'USD'
    # BTC in USD has 0 FX impact; 021550 CNY->USD drops slightly when USDCNY rises 7.00->7.10
    assert abs(Decimal(sub_usd['total_market_value']) - (Decimal('981') / Decimal('7.10') + Decimal('1050'))) < Decimal('0.01')

    # 3. Pure bond {007169} alone: zero fabricated intraday ripples!
    r_bond = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('display_currency', 'CNY')],
    )
    assert r_bond.status_code == 200
    bond = r_bond.json()
    assert bond['is_complete_selection'] is True
    assert Decimal(bond['total_market_value']) == Decimal('2000')
    assert Decimal(bond['net_pnl']) == Decimal('0')
    assert bond['data_quality']['has_intraday_series'] is False
    assert all(Decimal(p['net_pnl']) == Decimal('0') for p in bond['points'])

    # 4. Verify full portfolio was NOT mutated or polluted by sub-portfolio queries!
    full_after = client.get('/api/portfolio/live-pnl?display_currency=CNY&allow_sample=false').json()
    assert full_after['net_pnl'] == full_before['net_pnl']
    assert full_after['total_assets'] == full_before['total_assets']
    assert full_after['points'] == full_before['points']


def test_p2_counterexample_intraday_trade_between_bars_uses_real_execution_time_fx(client, monkeypatch):
    """First-round review counterexample:
    - 00:00: hold 0 shares of AAPL (USD).
    - 10:01: buy 1 share for 100 USD (fee=0), when USD/CNY = 7.00 (cost = 700 CNY).
    - 10:02: USD/CNY shifts from 7.00 to 7.10.
    - 10:05: next K-bar arrives, AAPL still 100 USD (val = 100 USD, price_pnl = 0).
    MUST report:
    - total_market_value = 710 CNY, net_capital_flow = 700 CNY (NOT booked as profit!),
    - net_pnl = +10 CNY (fx_pnl = +10 CNY, price_pnl = 0 CNY), NOT 0 CNY!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    fixed_now = datetime(2026, 12, 18, 10, 6, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(portfolio_live, 'now', lambda: fixed_now)

    # USD/CNY shifts from 7.00 to 7.10 at 10:02 BJ!
    _seed_fx(
        d17, d18,
        {'USD': '1', 'USDT': '1', 'CNY': '7.00'},
        {'USD': '1', 'USDT': '1', 'CNY': '7.10'},
        close_as_of_bj=datetime(2026, 12, 18, 10, 2, 0, tzinfo=BJ_TZ),
    )

    # Seed holding created via intraday buy at 10:01 (1 share @ 100 USD, external/cash funded)
    # Create an initial 0-share/small baseline or record a buy action at 10:01 BJ
    _add_holdings(client, [{
        'account_id': None, 'currency': 'USD', 'symbol': 'AAPL',
        'value': '100', 'quantity': '1', 'asset_type': 'stock',
        'market': 'US', 'market_symbol': 'AAPL',
        'as_of': '2026-12-18T10:01:00+08:00',
    }])
    # Inject exact intraday buy event at 10:01:00 BJ (+1 share @ 100 USD, fee 0) via position action delta
    monkeypatch.setattr(
        pnl_calendar, '_manual_action_intraday_deltas',
        lambda session, owner, acc_id, sym, day_s, day_e: [
            (datetime(2026, 12, 18, 10, 1, 0, tzinfo=BJ_TZ), Decimal('1'), Decimal('100'), Decimal('0'))
        ] if sym == 'AAPL' else [],
    )
    # Market bars ONLY at 10:00 and 10:05 (trade at 10:01 sits strictly BETWEEN two K-bars!)
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([
            (datetime(2026, 12, 17, 16, 0, 0, tzinfo=BJ_TZ), Decimal('100')),
            (datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ), Decimal('100')),
            (datetime(2026, 12, 18, 10, 5, 0, tzinfo=BJ_TZ), Decimal('100')),
        ], Decimal('100')),
    )

    full = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    k_aapl = next(a['asset_key'] for a in full['available_assets'] if a['symbol'] == 'AAPL')

    r_sub = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_aapl), ('display_currency', 'CNY')],
    )
    assert r_sub.status_code == 200, r_sub.text
    sub = r_sub.json()
    assert sub['is_complete_selection'] is True
    # At 10:01 trade locked 100 USD * 7.00 = 700 CNY; at 10:05 holding is worth 100 USD * 7.10 = 710 CNY!
    assert Decimal(sub['total_market_value']) == Decimal('710')
    assert Decimal(sub['net_capital_flow']) == Decimal('700')
    assert Decimal(sub['price_pnl']) == Decimal('0')
    assert Decimal(sub['fx_pnl']) == Decimal('10')
    assert Decimal(sub['net_pnl']) == Decimal('10')
    # Verify exact point-by-point curve: 10:01 has 0 PnL (buy principal NOT profit), 10:05 has +10 CNY!
    pt_1001 = next(p for p in sub['points'] if p['t'] == '10:01')
    pt_1005 = next(p for p in sub['points'] if p['t'] == '10:05')
    assert Decimal(pt_1001['net_pnl']) == Decimal('0')
    assert Decimal(pt_1001['total_assets']) == Decimal('700')
    assert Decimal(pt_1005['net_pnl']) == Decimal('10')
    assert Decimal(pt_1005['total_assets']) == Decimal('710')
    assert sub['data_quality']['flow_fx_estimated'] is True


def test_p2_partial_unvalued_missing_fx_no_rate1_fallback_and_gap_segmentation(client, monkeypatch):
    """Verify:
    1. Unvalued asset selected with valued asset -> `partial`, headline total/net_pnl None; alone -> `unavailable`.
    2. Missing cross-currency FX -> NEVER falls back to 1.0, marks `missing_fx_currencies` and `is_complete_selection=False`.
    3. Gap segmentation uses ONLY selected assets' active markets (45m CN blackout breaks CN feeder, NOT pure bond/US!).
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    t_1000 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1000)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_1000)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_1000)

    # Deliberately OMIT MYR from FX rates to verify zero 1.0 cross-currency fallback!
    _seed_fx(d17, d18, {'USD': '1', 'USDT': '1', 'CNY': '7.00'}, {'USD': '1', 'USDT': '1', 'CNY': '7.00'})

    _add_holdings(client, [
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '021550',
            'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '021550', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '007169',
            'value': '2000', 'quantity': '2000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007169', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'BRK-B',
            'value': '500', 'quantity': '1', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'BRK-B', 'as_of': '2026-12-17T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'MYR', 'symbol': 'MAYBANK',
            'value': '1000', 'quantity': '100', 'asset_type': 'stock',
            'market': 'MY', 'market_symbol': '1155.KL', 'as_of': '2026-12-17T15:00:00+08:00',
        },
    ])

    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (t_1000, {'dividends': {}, 'splits': {}})
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(d17, Decimal('1.0000'))])

    def _yahoo_t1000(sym, range_str='10d'):
        if sym == 'BRK-B':
            raise RuntimeError('Simulated BRK-B quote timeout')
        if sym == '1155.KL':
            return ([(datetime(2026, 12, 17, 16, 0, tzinfo=BJ_TZ), Decimal('10'))], Decimal('10'))
        return ([
            (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.000')),
            (datetime(2026, 12, 18, 9, 35, 0, tzinfo=BJ_TZ), Decimal('1.005')),
            (datetime(2026, 12, 18, 9, 45, 0, tzinfo=BJ_TZ), Decimal('1.008')),
            (datetime(2026, 12, 18, 9, 50, 0, tzinfo=BJ_TZ), Decimal('1.010')),
            (datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ), Decimal('1.012')),
        ], Decimal('1.000'))

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _yahoo_t1000)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)

    # Simulate 45-minute blackout (10:00 -> 10:45 BJ) returning with a FRESH 10:45 quote (missing 10:05..10:40 bars)
    t_1045 = datetime(2026, 12, 18, 10, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1045)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_1045)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_1045)

    def _yahoo_t1045(sym, range_str='10d'):
        bars, prev = _yahoo_t1000(sym, range_str)
        if sym == '159307.SZ':
            bars = list(bars) + [(datetime(2026, 12, 18, 10, 45, 0, tzinfo=BJ_TZ), Decimal('1.020'))]
        return (bars, prev)

    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _yahoo_t1045)
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)

    full = client.get('/api/portfolio/live-pnl?display_currency=CNY&allow_sample=false').json()
    by_sym = {a['symbol']: a['asset_key'] for a in full['available_assets']}

    # 1. Partial selection: 021550 (valued) + BRK-B (unvalued)
    sub_partial = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['021550']), ('asset_keys', by_sym['BRK-B']), ('display_currency', 'CNY')],
    ).json()
    assert sub_partial['status'] == 'partial'
    assert sub_partial['is_complete_selection'] is False
    assert sub_partial['total_market_value'] is None
    assert sub_partial['net_pnl'] is None
    assert sub_partial['covered_market_value'] is not None
    assert len(sub_partial['unvalued_items']) == 1 and sub_partial['unvalued_items'][0]['symbol'] == 'BRK-B'

    # 2. All-unvalued selection: BRK-B alone -> unavailable!
    sub_unavail = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['BRK-B']), ('display_currency', 'CNY')],
    ).json()
    assert sub_unavail['status'] == 'unavailable'
    assert sub_unavail['points'] == []
    assert sub_unavail['total_market_value'] is None

    # 3. Missing MYR FX when displaying in CNY -> NEVER fall back to 1.0!
    sub_nofx = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['021550']), ('asset_keys', by_sym['MAYBANK']), ('display_currency', 'CNY')],
    ).json()
    assert sub_nofx['is_complete_selection'] is False
    assert sub_nofx['missing_fx_currencies'] == ['MYR']
    assert sub_nofx['total_market_value'] is None
    assert sub_nofx['net_pnl'] is None

    # 4. Selected-subset gap segmentation:
    #    - 021550 (CN) HAS 45m unbacked blackout 10:00 -> 10:45 -> 1 gap segment!
    sub_cn = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['021550']), ('display_currency', 'CNY')],
    ).json()
    assert len(sub_cn['data_quality']['gap_segments']) == 1
    assert sub_cn['points'][-1]['gap_before'] is True

    #    - 007169 (pure bond, no intraday market) -> ZERO false gaps!
    sub_bond = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', by_sym['007169']), ('display_currency', 'CNY')],
    ).json()
    assert sub_bond['data_quality']['gap_segments'] == []
    assert all(p['gap_before'] is False for p in sub_bond['points'])


def test_p2_holding_invalidation_dedupe_empty_and_owner_isolation(client, monkeypatch):
    """Verify:
    1. Duplicate asset_keys deduplicated cleanly (never double-counted).
    2. Empty selection returns honest `empty_selection`.
    3. Stale/removed holding key triggers `has_invalid_selection=True` & explicit `invalid_selections`.
    4. Owner isolation: different owners have distinct `owner_fingerprint` & cannot access each other's per-asset docs.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    fixed_now = datetime(2026, 12, 18, 14, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)
    monkeypatch.setattr(portfolio_live, 'now', lambda: fixed_now)
    _seed_fx(d17, d18, {'USD': '1', 'USDT': '1', 'CNY': '7.00'}, {'USD': '1', 'USDT': '1', 'CNY': '7.00'})

    _add_holdings(client, [{
        'account_id': None, 'currency': 'CNY', 'symbol': '007169',
        'value': '2000', 'quantity': '2000', 'asset_type': 'fund',
        'market': 'FUND_CN', 'market_symbol': '007169', 'as_of': '2026-12-17T15:00:00+08:00',
    }])
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(d17, Decimal('1.0000'))])
    full = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    k_bond = full['available_assets'][0]['asset_key']

    # 1. Duplicate keys deduplicated (never 4000!)
    sub_dup = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('asset_keys', k_bond), ('display_currency', 'CNY')],
    ).json()
    assert sub_dup['selected_count'] == 1
    assert Decimal(sub_dup['total_market_value']) == Decimal('2000')

    # 2. Empty selection
    sub_empty = client.get('/api/portfolio/live-pnl/subportfolio?display_currency=CNY').json()
    assert sub_empty['status'] == 'empty_selection'
    assert sub_empty['selected_count'] == 0
    assert sub_empty['points'] == []

    # 3. Invalidated/removed holding key alongside valid key
    stale_key = 'stock:US:USD:SOLD_OUT'
    sub_inv = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('asset_keys', stale_key), ('display_currency', 'CNY')],
    ).json()
    assert sub_inv['has_invalid_selection'] is True
    assert len(sub_inv['invalid_selections']) == 1
    assert sub_inv['invalid_selections'][0]['asset_key'] == stale_key
    assert sub_inv['selected_keys'] == [k_bond]
    assert Decimal(sub_inv['total_market_value']) == Decimal('2000')

    # 4. Owner isolation: owner B has different fingerprint & zero access to owner A's persisted per-asset doc
    fp_a = owner_fingerprint('legacy')
    fp_b = owner_fingerprint('other-local-owner')
    assert fp_a != fp_b
    with Session() as s:
        assert subp.load_per_asset_live_doc(s, 'legacy', d18.isoformat()) is not None
        assert subp.load_per_asset_live_doc(s, 'other-local-owner', d18.isoformat()) is None


def test_p2_repeated_sampling_pure_bond_and_closed_market_never_fake_intraday_series_but_preserve_fx(client, monkeypatch):
    """Real-API reproduction regression test:
    - Repeated periodic sampling ticks on a closed/weekend day (or weekday for pure bond 007169 + closed stock AAPL)
      MUST NOT turn periodic snapshots into `has_intraday_series=True` or `status_label='子组合实时跟踪'`.
    - Both `available_assets[].has_intraday_series` and `data_quality.has_intraday_series` MUST stay False.
    - Cross-currency FX translation (e.g. viewing CNY pure bond 007169 in USD when USD/CNY shifts 7.0 -> 7.1,
      or viewing closed USD stock AAPL in CNY) MUST still be preserved accurately!
    - Even if a legacy persisted `livepnl_assets` doc already had a periodic snapshot point on 007169 (without
      `intraday_quote=True`), it is still classified as non-intraday (`has_intraday_series=False`).
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    d18 = date(2026, 12, 18)  # Friday
    d19 = date(2026, 12, 19)  # Saturday (weekend closed!)
    _seed_fx(
        d18, d19,
        {'USD': '1', 'USDT': '1', 'CNY': '7.00'},
        {'USD': '1', 'USDT': '1', 'CNY': '7.10'},
        close_as_of_bj=datetime(2026, 12, 19, 10, 0, 0, tzinfo=BJ_TZ),
    )
    _add_holdings(client, [
        {
            'account_id': None, 'currency': 'CNY', 'symbol': '007169',
            'value': '2000', 'quantity': '2000', 'asset_type': 'fund',
            'market': 'FUND_CN', 'market_symbol': '007169', 'as_of': '2026-12-18T15:00:00+08:00',
        },
        {
            'account_id': None, 'currency': 'USD', 'symbol': 'AAPL',
            'value': '1000', 'quantity': '5', 'asset_type': 'stock',
            'market': 'US', 'market_symbol': 'AAPL', 'as_of': '2026-12-18T15:00:00+08:00',
        },
    ])

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(d18, Decimal('1.0000'))])
    # Weekend: AAPL has only Friday's last bar (ZERO bars on Saturday 2026-12-19!)
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([(datetime(2026, 12, 18, 16, 0, 0, tzinfo=BJ_TZ), Decimal('200'))], Decimal('200')),
    )

    # Simulate 3 repeated periodic sampling ticks across Saturday (10:05, 10:15, 10:25 BJ)
    for mm in (5, 15, 25):
        t_tick = datetime(2026, 12, 19, 10, mm, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
        monkeypatch.setattr(pnl_calendar, 'now', lambda t=t_tick: t)
        monkeypatch.setattr(fx_mod, 'now', lambda t=t_tick: t)
        monkeypatch.setattr(portfolio_live, 'now', lambda t=t_tick: t)
        portfolio_live._clear_shared_quote_cache()
        with Session.begin() as s:
            portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d19, force_live=True, allow_network=True)

    full = client.get('/api/portfolio/live-pnl?display_currency=CNY&allow_sample=false').json()
    avail_by_sym = {a['symbol']: a for a in full['available_assets']}
    # Neither pure bond 007169 nor weekend-closed AAPL may claim `has_intraday_series=True`!
    assert avail_by_sym['007169']['has_intraday_series'] is False
    assert avail_by_sym['AAPL']['has_intraday_series'] is False

    k_bond = avail_by_sym['007169']['asset_key']
    k_aapl = avail_by_sym['AAPL']['asset_key']

    # 1. Select ONLY 007169 in CNY: has_intraday_series=False, NOT "子组合实时跟踪"!
    sub_bond_cny = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('display_currency', 'CNY')],
    ).json()
    assert sub_bond_cny['data_quality']['has_intraday_series'] is False
    assert sub_bond_cny['status_label'] != '子组合实时跟踪'
    assert '日更' in sub_bond_cny['status_label'] or '休市' in sub_bond_cny['status_label']
    assert Decimal(sub_bond_cny['total_market_value']) == Decimal('2000')
    assert Decimal(sub_bond_cny['net_pnl']) == Decimal('0')

    # 2. Switch 007169 to USD: FX translation (7.00 -> 7.10) IS preserved while has_intraday_series stays False!
    sub_bond_usd = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('display_currency', 'USD')],
    ).json()
    assert sub_bond_usd['data_quality']['has_intraday_series'] is False
    assert sub_bond_usd['status_label'] != '子组合实时跟踪'
    assert Decimal(sub_bond_usd['price_pnl']) == Decimal('0')
    expected_fx_usd = Decimal('2000') / Decimal('7.10') - Decimal('2000') / Decimal('7.00')
    assert abs(Decimal(sub_bond_usd['fx_pnl']) - expected_fx_usd) < Decimal('0.001')
    assert abs(Decimal(sub_bond_usd['net_pnl']) - expected_fx_usd) < Decimal('0.001')

    # 3. Select ONLY weekend-closed AAPL in CNY: has_intraday_series=False, preserves +100 CNY FX translation!
    sub_aapl_cny = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_aapl), ('display_currency', 'CNY')],
    ).json()
    assert sub_aapl_cny['data_quality']['has_intraday_series'] is False
    assert sub_aapl_cny['status_label'] != '子组合实时跟踪'
    assert '休市' in sub_aapl_cny['status_label'] or '日更' in sub_aapl_cny['status_label']
    assert Decimal(sub_aapl_cny['price_pnl']) == Decimal('0')
    assert Decimal(sub_aapl_cny['fx_pnl']) == Decimal('100')
    assert Decimal(sub_aapl_cny['net_pnl']) == Decimal('100')
    assert Decimal(sub_aapl_cny['total_market_value']) == Decimal('7100')

    # 4. Backward-compatibility check: inject a legacy periodic snapshot point (without `intraday_quote=True`
    #    and without `has_intraday_series` field) on 007169 and verify it STILL reports False!
    with Session.begin() as s:
        skey = subp.sub_assets_setting_key('legacy', d19.isoformat())
        row = s.get(Setting, skey)
        doc = dict(row.value)
        doc['assets'] = dict(doc['assets'])
        b_copy = dict(doc['assets'][k_bond])
        b_copy.pop('has_intraday_series', None)
        b_copy['points'] = [{'ts': int(datetime(2026, 12, 19, 10, 25, tzinfo=BJ_TZ).timestamp()), 't': '10:25', 'val': '2000', 'pnl': '0', 'backfilled': False}]
        doc['assets'][k_bond] = b_copy
        row.value = doc

    sub_legacy = client.get(
        '/api/portfolio/live-pnl/subportfolio',
        params=[('asset_keys', k_bond), ('display_currency', 'CNY')],
    ).json()
    assert sub_legacy['data_quality']['has_intraday_series'] is False
    assert sub_legacy['available_assets'][0]['has_intraday_series'] is False or all(
        (not a['has_intraday_series']) for a in sub_legacy['available_assets'] if a['asset_key'] == k_bond
    )
    assert sub_legacy['status_label'] != '子组合实时跟踪'

