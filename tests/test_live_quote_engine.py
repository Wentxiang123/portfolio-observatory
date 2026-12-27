"""Isolated unit & API tests for the decoupled 3-stage second-level live engine (no public network)."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from test_api import client, isolated_uploads
from app import calendar_scheduler, fx as fx_mod, live_quote_engine as live_eng, pnl_calendar, portfolio_live
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ


def _seed_fx(day_open: date, day_close: date, cny_rate: str = '7.00'):
    ts = datetime(day_close.year, day_close.month, day_close.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    with Session.begin() as s:
        for d in (day_open, day_close):
            fixing = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
            fx_mod.save_historical_fx_day(s, d, {
                'date': d.isoformat(), 'fx_as_of_date': d.isoformat(), 'base': 'USD',
                'rates': {'USD': '1', 'USDT': '1', 'CNY': cny_rate, 'MYR': '4.40'},
                'source': 'TestFX', 'as_of': fixing.isoformat(), 'fetched_at': ts.isoformat(),
                'is_estimated': False, 'estimated_currencies': [],
            })


def test_decoupled_3stage_live_engine_recompute_zero_db_write_and_monotonic_persist(client, monkeypatch):
    """Verify full 3-stage decoupled architecture:
    1. Dynamic cadence metadata reports truthful 2s recompute/push, 5s stock poll, 30s persist (NOT hardcoded 60s).
    2. Stage 1 ticks (OKX WS + Yahoo stock + target ETF for CN feeder) trigger Stage 2 in-memory recomputation
       with ZERO PostgreSQL writes; pure bond remains untouched; anomalous >12% ETF jump is guarded.
    3. Stage 3 persistence preserves strictly monotonic `seq` above in-memory ticks and reuses hub WS tick.
    4. Midnight rollover discards previous day's in-memory overlay cleanly.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()

    t0 = datetime(2026, 12, 17, 10, 30, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    clock_state = {'now': t0}
    monkeypatch.setattr(pnl_calendar, 'now', lambda: clock_state['now'])
    monkeypatch.setattr(fx_mod, 'now', lambda: clock_state['now'])
    _seed_fx(date(2026, 12, 16), date(2026, 12, 17), '7.00')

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
            {
                'account_id': None, 'currency': 'CNY', 'symbol': '007169',
                'value': '1000', 'quantity': '1000', 'asset_type': 'fund',
                'market': 'FUND_CN', 'market_symbol': '007169',
                'as_of': '2026-12-16T15:00:00+08:00',
            },
        ],
    }).status_code == 200

    rest_spot_calls = {'n': 0}

    def fake_fund(code):
        return [(date(2026, 12, 16), Decimal('2.00'))] if code == '007466' else [(date(2026, 12, 16), Decimal('1.00'))]

    def fake_okx_candles(inst_id, target_day):
        return [
            (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('50')),
            (datetime(2026, 12, 17, 10, 25, tzinfo=BJ_TZ), Decimal('52')),
        ]

    def fake_okx_spot(inst_id):
        rest_spot_calls['n'] += 1
        return (clock_state['now'].astimezone(BJ_TZ), Decimal('52'))

    def fake_yahoo(sym, range_str='10d'):
        pnl_calendar._YAHOO_EVENTS_CACHE[sym] = (clock_state['now'], {'dividends': {}, 'splits': {}})
        if sym == '512890.SS':
            return (
                [
                    (datetime(2026, 12, 16, 14, 55, tzinfo=BJ_TZ), Decimal('1.00')),
                    (datetime(2026, 12, 17, 10, 25, tzinfo=BJ_TZ), Decimal('1.02')),  # +2% -> feeder +19 CNY
                ],
                Decimal('1.00'),
            )
        return (
            [
                (datetime(2026, 12, 16, 23, 55, tzinfo=BJ_TZ), Decimal('200')),
                (datetime(2026, 12, 17, 4, 0, tzinfo=BJ_TZ), Decimal('200')),
            ],
            Decimal('200'),
        )

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', fake_fund)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_intraday_for_day', fake_okx_candles)
    monkeypatch.setattr(pnl_calendar, 'fetch_okx_spot_ticker', fake_okx_spot)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', fake_yahoo)

    # 1. Stage 3 initial persistence establishes canonical DB baseline
    r_base = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert r_base['is_complete_portfolio'] is True
    # Base PnL: SOL (+4*7=+28) + AMZN (0) + 007466 (+19) + 007169 (0) = +47 CNY
    assert abs(Decimal(r_base['net_pnl']) - Decimal('47')) < Decimal('0.01')
    assert abs(Decimal(r_base['net_pnl_no_fund_est']) - Decimal('28')) < Decimal('0.01')

    # Verify truthful dynamic cadence metadata (no hardcoded 60s!)
    dq = r_base['data_quality']
    assert dq['sample_interval_sec'] == live_eng.PERSIST_INTERVAL_SEC == 30
    assert dq['persist_interval_sec'] == 30
    assert dq['recompute_interval_sec'] == 2
    assert dq['max_push_interval_sec'] == 2
    assert dq['stock_poll_interval_sec'] == 5
    assert calendar_scheduler.live_sample_slot(datetime(2026, 12, 17, 10, 30, 45, tzinfo=BJ_TZ)).second == 30

    # Check DB persisted seq before in-memory ticks
    with Session() as s:
        db_row_before = s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17'))
        db_seq_before = int(db_row_before.value['latest_seq'])
        db_upd_before = db_row_before.value['updated_at']

    # 2. Stage 1 live ticks arrive 3 seconds later -> Stage 2 in-memory recompute (ZERO DB writes!)
    t1 = t0 + timedelta(seconds=3)
    clock_state['now'] = t1
    live_eng.LIVE_QUOTE_HUB.set_crypto_connection_state(connected=True, mode='websocket')
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('SOL-USDT', Decimal('55'), t1.astimezone(BJ_TZ), source='OKX WS 443', mode='websocket')
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('AMZN', Decimal('203'), t1.astimezone(BJ_TZ), source='Yahoo Fast')
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', Decimal('1.04'), t1.astimezone(BJ_TZ), source='Yahoo Fast')

    mem_doc = live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t1)
    assert mem_doc is not None
    assert int(mem_doc['latest_seq']) == db_seq_before + 1

    # GET /api/portfolio/live-pnl serves the fresh in-memory recomputed view immediately!
    r_mem = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
    # Expected PnL: SOL (+10*7=+70) + AMZN (+3*7=+21) + 007466 (+38) + 007169 (0) = +129 CNY!
    # No-fund-est: SOL (+70) + AMZN (+21) = +91 CNY!
    assert abs(Decimal(r_mem['net_pnl']) - Decimal('129')) < Decimal('0.01')
    assert abs(Decimal(r_mem['net_pnl_no_fund_est']) - Decimal('91')) < Decimal('0.01')
    assert abs(Decimal(r_mem['breakdown']['crypto']) - Decimal('70')) < Decimal('0.01')
    assert abs(Decimal(r_mem['breakdown']['equity']) - Decimal('21')) < Decimal('0.01')
    assert abs(Decimal(r_mem['breakdown']['cn_fund']) - Decimal('38')) < Decimal('0.01')
    assert r_mem['data_quality']['crypto_ws_connected'] is True
    assert r_mem['data_quality']['crypto_quote_mode'] == 'websocket'
    assert r_mem['seq'] == db_seq_before + 1

    # Pure bond 007169 remains untouched (0 PnL), feeder 007466 detail updated to +38
    fd_7466 = next(f for f in r_mem['fund_details'] if f['fund_code'] == '007466')
    fd_7169 = next(f for f in r_mem['fund_details'] if f['fund_code'] == '007169')
    assert abs(Decimal(fd_7466['pnl']) - Decimal('38')) < Decimal('0.01')
    assert Decimal(fd_7169['pnl']) == Decimal('0')

    # Confirm ZERO PostgreSQL writes happened during Stage 2!
    with Session() as s:
        db_row_after_mem = s.get(Setting, portfolio_live.live_setting_key('legacy', '2026-12-17'))
        assert int(db_row_after_mem.value['latest_seq']) == db_seq_before
        assert db_row_after_mem.value['updated_at'] == db_upd_before

    # Anomalous >12% ETF tick without ex-div is safely ignored by Stage 2!
    t2 = t1 + timedelta(seconds=3)
    clock_state['now'] = t2
    live_eng.LIVE_QUOTE_HUB.set_yahoo_tick('512890.SS', Decimal('1.25'), t2.astimezone(BJ_TZ), source='Yahoo Fast')
    live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=t2, force=True)
    r_guard = client.get('/api/portfolio/live-pnl?display_currency=CNY').json()
    # 007466 falls back to baseline +19 (NEVER accepts +25% bogus jump -> +237.5!)
    assert abs(Decimal(r_guard['breakdown']['cn_fund']) - Decimal('19')) < Decimal('0.01')
    mem_seq_before_persist = r_guard['seq']

    # 3. Stage 3 persistence 30s later: seq stays strictly monotonic (> mem_seq_before_persist)
    #    and reuses fresh WS tick from LiveQuoteHub without calling REST fetch_okx_spot_ticker!
    t3 = t0 + timedelta(seconds=32)
    clock_state['now'] = t3
    live_eng.LIVE_QUOTE_HUB.set_crypto_tick('SOL-USDT', Decimal('56'), t3.astimezone(BJ_TZ), source='OKX WS 443', mode='websocket')
    rest_calls_before = rest_spot_calls['n']
    r_persist = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY').json()
    assert rest_spot_calls['n'] == rest_calls_before  # Reused WS tick, 0 extra REST calls!
    assert r_persist['seq'] > mem_seq_before_persist
    assert abs(Decimal(r_persist['breakdown']['crypto']) - Decimal('84')) < Decimal('0.01')  # (+6 * 2 * 7 = +84 CNY)

    # 4. Midnight rollover discards previous day's in-memory overlay cleanly
    next_day = datetime(2026, 12, 18, 0, 1, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    assert live_eng.recompute_owner_live_doc_in_memory('legacy', now_utc=next_day) is None
    assert live_eng.get_memory_live_doc('legacy', '2026-12-17') is None
